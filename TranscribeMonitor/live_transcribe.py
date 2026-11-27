#!/usr/bin/env python3
"""
데스크탑에서 재생되는 오디오(loopback)를 실시간으로 인식해서
터미널에 출력하고 txt 파일로 저장하는 프로그램.

- 오디오 캡처 : soundcard (Windows WASAPI loopback / Linux PulseAudio monitor)
- STT 엔진    : faster-whisper (OpenAI Whisper의 오픈소스 재구현, 완전 무료/로컬 실행)

사용 예:
    python live_transcribe.py                       # 기본: 한국어, small 모델, CPU
    python live_transcribe.py --list-devices        # 장치 목록 확인
    python live_transcribe.py --model medium --device cuda
    python live_transcribe.py --language auto       # 언어 자동 감지
    python live_transcribe.py --device-name BlackHole   # macOS (BlackHole 사용 시)
종료: Ctrl+C
"""
import argparse
import collections
import queue
import sys
import threading
import time
import warnings
from datetime import datetime

import numpy as np
import soundcard as sc
from faster_whisper import WhisperModel

# 재생 중 버퍼 불연속 경고 숨김 (동작에는 영향 없음)
# soundcard 버전에 따라 이 경고 클래스가 없을 수 있어 안전하게 처리
_sc_warning = getattr(sc, "SoundcardRuntimeWarning", None)
if _sc_warning is not None:
    warnings.filterwarnings("ignore", category=_sc_warning)

SAMPLE_RATE = 16000          # Whisper 입력 샘플레이트
BLOCK_SEC = 0.1              # 한 번에 읽는 오디오 길이
PRE_ROLL_BLOCKS = 3          # 발화 시작 직전 0.3초를 같이 붙여서 첫 음절 잘림 방지


def parse_args():
    p = argparse.ArgumentParser(description="실시간 시스템 오디오 STT")
    p.add_argument("--model", default="small",
                   help="tiny/base/small/medium/large-v3/large-v3-turbo (기본: small)")
    p.add_argument("--language", default="ko",
                   help="인식 언어 코드 (ko, en, ja ...) 또는 auto (기본: ko)")
    p.add_argument("--device", default="cpu", choices=["cpu", "cuda"],
                   help="추론 장치 (기본: cpu)")
    p.add_argument("--compute-type", default=None,
                   help="기본: cpu=int8, cuda=float16")
    p.add_argument("--out", default=None,
                   help="저장할 txt 파일 (기본: transcript_날짜시간.txt)")
    p.add_argument("--device-name", default=None,
                   help="캡처할 장치 이름 일부 (기본: 현재 기본 스피커의 loopback)")
    p.add_argument("--list-devices", action="store_true", help="캡처 가능한 장치 목록 출력")
    p.add_argument("--silence-thresh", type=float, default=0.003,
                   help="무음 판정 RMS 임계값 (기본: 0.003, 배경소음이 있으면 올리기)")
    p.add_argument("--silence-sec", type=float, default=0.7,
                   help="이 시간 이상 무음이면 문장 끝으로 판단 (기본: 0.7초)")
    p.add_argument("--max-sec", type=float, default=15.0,
                   help="한 덩어리의 최대 길이 (기본: 15초)")
    p.add_argument("--min-sec", type=float, default=0.5,
                   help="이보다 짧은 소리는 무시 (기본: 0.5초)")
    return p.parse_args()


def list_devices():
    print("== 캡처 가능한 장치 (loopback 포함) ==")
    for m in sc.all_microphones(include_loopback=True):
        print(" -", m.name)
    print("\n기본 스피커:", sc.default_speaker().name)


def find_capture_device(name=None):
    mics = sc.all_microphones(include_loopback=True)
    if name:
        for m in mics:
            if name.lower() in m.name.lower():
                return m
        sys.exit(f"'{name}' 이름이 들어간 장치를 찾지 못했습니다. --list-devices 로 확인하세요.")
    try:
        return sc.get_microphone(sc.default_speaker().name, include_loopback=True)
    except Exception:
        sys.exit("기본 스피커의 loopback 장치를 찾지 못했습니다.\n"
                 "macOS라면 BlackHole 설치 후 --device-name BlackHole 로 지정하세요.")


def capture_loop(mic, seg_q, args, stop):
    """오디오를 계속 읽으면서 무음 기준으로 발화 단위로 잘라 seg_q에 넣는다."""
    block = int(SAMPLE_RATE * BLOCK_SEC)
    pre_roll = collections.deque(maxlen=PRE_ROLL_BLOCKS)
    buf, speech, silent_sec, speech_sec = [], False, 0.0, 0.0

    def flush():
        nonlocal buf, speech, silent_sec, speech_sec
        if buf and speech_sec >= args.min_sec:
            seg_q.put(np.concatenate(buf))
        buf, speech, silent_sec, speech_sec = [], False, 0.0, 0.0

    try:
        with mic.recorder(samplerate=SAMPLE_RATE, channels=1) as rec:
            while not stop.is_set():
                data = rec.record(numframes=block)[:, 0].astype(np.float32)
                rms = float(np.sqrt(np.mean(data ** 2)))

                if rms >= args.silence_thresh:
                    if not speech:
                        speech = True
                        buf = list(pre_roll)
                    silent_sec = 0.0
                    speech_sec += BLOCK_SEC
                    buf.append(data)
                elif speech:
                    silent_sec += BLOCK_SEC
                    buf.append(data)
                    if silent_sec >= args.silence_sec:
                        flush()
                else:
                    pre_roll.append(data)

                if speech and (len(buf) * BLOCK_SEC) >= args.max_sec:
                    flush()
            flush()
    except Exception as e:  # 장치 오류 등
        print(f"\n[캡처 오류] {e}", file=sys.stderr)
        stop.set()


def transcribe_loop(model, seg_q, args, out_file):
    """seg_q에서 오디오 덩어리를 꺼내 STT → 터미널 출력 + 파일 저장."""
    language = None if args.language == "auto" else args.language
    while True:
        audio = seg_q.get()
        if audio is None:
            break
        segments, _ = model.transcribe(
            audio,
            language=language,
            beam_size=5,
            vad_filter=True,                  # 음성 아닌 구간 제거 → 환각(헛소리) 감소
            condition_on_previous_text=False,
        )
        text = " ".join(s.text.strip() for s in segments).strip()
        if not text:
            continue
        line = f"[{datetime.now():%H:%M:%S}] {text}"
        print(line, flush=True)
        out_file.write(line + "\n")
        out_file.flush()                      # 비정상 종료돼도 내용 보존


def main():
    args = parse_args()
    if args.list_devices:
        list_devices()
        return

    out_path = args.out or f"transcript_{datetime.now():%Y%m%d_%H%M%S}.txt"
    compute_type = args.compute_type or ("float16" if args.device == "cuda" else "int8")

    mic = find_capture_device(args.device_name)
    print(f"캡처 장치 : {mic.name}")
    print(f"모델 로딩 : {args.model} ({args.device}, {compute_type}) - 처음엔 모델 다운로드로 시간이 걸립니다...")
    model = WhisperModel(args.model, device=args.device, compute_type=compute_type)
    print(f"저장 파일 : {out_path}")
    print("듣는 중... (종료: Ctrl+C)\n" + "-" * 60)

    seg_q = queue.Queue()
    stop = threading.Event()

    with open(out_path, "a", encoding="utf-8") as out_file:
        cap = threading.Thread(target=capture_loop, args=(mic, seg_q, args, stop), daemon=True)
        wrk = threading.Thread(target=transcribe_loop, args=(model, seg_q, args, out_file))
        cap.start()
        wrk.start()
        try:
            while not stop.is_set():
                time.sleep(0.3)
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            cap.join(timeout=3)
            seg_q.put(None)       # 남은 덩어리까지 처리한 뒤 종료
            wrk.join()
    print(f"\n종료. 결과 저장됨: {out_path}")


if __name__ == "__main__":
    main()
