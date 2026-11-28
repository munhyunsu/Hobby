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

# 큐 아이템 하나 = 잘라낸 발화 오디오 한 덩어리 + 길이(초) + 큐에 들어간 시각
SegItem = collections.namedtuple("SegItem", "audio dur t_in")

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
    p.add_argument("--max-backlog-sec", type=float, default=30.0,
                   help="처리 대기 중인 오디오 총 길이가 이 값(초)을 넘으면 "
                        "가장 오래된 것부터 버려서 큐가 무한정 쌓이는 것을 막음 (기본: 30초, 0=무제한)")
    p.add_argument("--monitor-interval", type=float, default=5.0,
                   help="대기열 상태를 stderr에 찍는 주기(초) (기본: 5초, 0=끄기)")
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


class Backlog:
    """큐 + '지금 대기 중인 오디오가 총 몇 초 분량인지'를 함께 관리.

    STT 처리(특히 CPU + large 모델)가 실시간보다 느리면 큐가 끝없이 쌓일 수 있다.
    max_sec을 넘어서면 가장 오래된 항목부터 버려서(최신 음성을 우선) 총량을 제한하고,
    몇 초 분량을 버렸는지 알 수 있게 카운트한다.
    """

    def __init__(self, max_sec=0.0):
        self.max_sec = max_sec
        self._q = queue.Queue()
        self._lock = threading.Lock()
        self._pending_sec = 0.0
        self.dropped_sec_total = 0.0
        self.dropped_count_total = 0

    def put(self, audio, dur):
        dropped_now = 0
        with self._lock:
            while self.max_sec > 0 and self._pending_sec + dur > self.max_sec and not self._q.empty():
                old = self._q.get_nowait()
                self._pending_sec -= old.dur
                self.dropped_sec_total += old.dur
                self.dropped_count_total += 1
                dropped_now += 1
            self._q.put(SegItem(audio, dur, time.time()))
            self._pending_sec += dur
        return dropped_now

    def put_sentinel(self):
        self._q.put(None)

    def get(self):
        item = self._q.get()
        return item

    def mark_done(self, dur):
        with self._lock:
            self._pending_sec -= dur

    def snapshot(self):
        with self._lock:
            return self._pending_sec, self._q.qsize()


def capture_loop(mic, backlog, args, stop):
    """오디오를 계속 읽으면서 무음 기준으로 발화 단위로 잘라 backlog에 넣는다."""
    block = int(SAMPLE_RATE * BLOCK_SEC)
    pre_roll = collections.deque(maxlen=PRE_ROLL_BLOCKS)
    buf, speech, silent_sec, speech_sec = [], False, 0.0, 0.0

    def flush():
        nonlocal buf, speech, silent_sec, speech_sec
        if buf and speech_sec >= args.min_sec:
            audio = np.concatenate(buf)
            dur = len(audio) / SAMPLE_RATE
            dropped = backlog.put(audio, dur)
            if dropped:
                print(f"[경고] 처리 속도가 못 따라가서 오래된 오디오 {dropped}개 구간을 버렸습니다 "
                      f"(--max-backlog-sec={args.max_backlog_sec}). "
                      f"더 작은 --model 이나 --device cuda 사용을 고려하세요.",
                      file=sys.stderr, flush=True)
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


def transcribe_loop(model, backlog, args, out_file):
    """backlog에서 오디오 덩어리를 꺼내 STT → 터미널 출력 + 파일 저장."""
    language = None if args.language == "auto" else args.language
    while True:
        item = backlog.get()
        if item is None:
            break
        wait_sec = time.time() - item.t_in     # 큐에서 대기한 시간 (처리 지연의 신호)
        t0 = time.time()
        segments, _ = model.transcribe(
            item.audio,
            language=language,
            beam_size=5,
            vad_filter=True,                  # 음성 아닌 구간 제거 → 환각(헛소리) 감소
            condition_on_previous_text=False,
        )
        text = " ".join(s.text.strip() for s in segments).strip()
        proc_sec = time.time() - t0
        backlog.mark_done(item.dur)

        if not text:
            continue
        line = f"[{datetime.now():%H:%M:%S}] {text}"
        # 큐 대기가 오디오 길이보다 오래 걸리기 시작하면(즉 처리 속도 < 실시간) 눈에 띄게 경고
        if wait_sec > item.dur:
            line += f"  ⚠ 지연 {wait_sec:.1f}s (처리 {proc_sec:.1f}s / 음성 {item.dur:.1f}s)"
        print(line, flush=True)
        out_file.write(line + "\n")
        out_file.flush()                      # 비정상 종료돼도 내용 보존


def monitor_loop(backlog, args, stop):
    """주기적으로 대기열 상태(쌓인 초 수, 버린 양)를 stderr에 찍는다."""
    if args.monitor_interval <= 0:
        return
    while not stop.wait(args.monitor_interval):
        pending_sec, qsize = backlog.snapshot()
        msg = f"[모니터] 대기 중인 오디오 {pending_sec:.1f}s ({qsize}개 구간)"
        if backlog.dropped_count_total:
            msg += f" | 누적 드롭 {backlog.dropped_sec_total:.1f}s ({backlog.dropped_count_total}개)"
        print(msg, file=sys.stderr, flush=True)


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

    backlog = Backlog(max_sec=args.max_backlog_sec)
    stop = threading.Event()
    if args.max_backlog_sec > 0:
        print(f"대기열 상한  : {args.max_backlog_sec:.0f}초 분량 (넘으면 오래된 구간부터 버림)")
    if args.monitor_interval > 0:
        print(f"모니터 주기 : {args.monitor_interval:.0f}초마다 대기열 상태를 stderr에 출력")

    with open(out_path, "a", encoding="utf-8") as out_file:
        cap = threading.Thread(target=capture_loop, args=(mic, backlog, args, stop), daemon=True)
        wrk = threading.Thread(target=transcribe_loop, args=(model, backlog, args, out_file))
        mon = threading.Thread(target=monitor_loop, args=(backlog, args, stop), daemon=True)
        cap.start()
        wrk.start()
        mon.start()
        try:
            while not stop.is_set():
                time.sleep(0.3)
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            cap.join(timeout=3)
            backlog.put_sentinel()   # 남은 덩어리까지 처리한 뒤 종료
            wrk.join()
    if backlog.dropped_count_total:
        print(f"\n[요약] 처리 속도 부족으로 총 {backlog.dropped_sec_total:.1f}초 "
              f"({backlog.dropped_count_total}개 구간)를 인식하지 못하고 버렸습니다. "
              f"더 작은 모델이나 GPU 사용을 고려하세요.")
    print(f"종료. 결과 저장됨: {out_path}")


if __name__ == "__main__":
    main()
