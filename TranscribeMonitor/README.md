# 실시간 데스크탑 오디오 STT

`live_transcribe.py` — 데스크탑에서 재생되는 소리(스피커 출력)를 실시간으로 캡처해서
[faster-whisper](https://github.com/SYSTRAN/faster-whisper)(오픈소스 Whisper, 완전 무료·로컬 실행)로
STT 한 뒤, 터미널에 계속 띄우면서 동시에 txt 파일로 저장합니다.

## 1. 설치

```bash
pip install -r requirements.txt
```

- `faster-whisper` : STT 엔진 (모델 자체는 첫 실행 시 자동 다운로드, 이후엔 로컬 캐시 사용 — 인터넷 요금 외 비용 없음)
- `soundcard`      : 스피커 출력을 그대로 캡처(loopback)하는 라이브러리
- `numpy`

## 2. OS별 준비사항

**중요:** "데스크탑에서 재생되는 오디오"를 잡으려면 마이크가 아니라 스피커 출력을 그대로 가로채는
**loopback(모니터) 장치**가 필요합니다. OS마다 준비가 다릅니다.

- **Windows**: 별도 설정 필요 없음. WASAPI가 스피커의 loopback을 기본 제공합니다.
- **Linux (PulseAudio/PipeWire)**: 대부분 기본 제공됩니다 (`<스피커이름>.monitor`). 안 잡히면
  `pactl list sources` 로 `.monitor` 장치 이름을 확인하세요.
- **macOS**: macOS는 시스템 오디오 loopback을 기본 제공하지 않습니다. 무료 가상 오디오 장치인
  [BlackHole](https://github.com/ExistentialAudio/BlackHole) (2ch)를 설치하고,
  "오디오 MIDI 설정"에서 출력 장치를 BlackHole(또는 내장 출력 + BlackHole 멀티출력 장치)로 잡아준 뒤
  `--device-name BlackHole` 옵션으로 실행하세요.

## 3. 사용법

```bash
# 캡처 가능한 장치 목록 확인
python live_transcribe.py --list-devices

# 기본 실행 (한국어, small 모델, CPU)
python live_transcribe.py

# 더 정확하게 (느림, CPU에서는 medium까지 권장)
python live_transcribe.py --model medium

# NVIDIA GPU가 있으면 훨씬 빠름
python live_transcribe.py --model large-v3 --device cuda

# 언어 자동 감지 (여러 언어가 섞여 나올 때)
python live_transcribe.py --language auto

# 저장 파일 지정
python live_transcribe.py --out meeting_20260919.txt

# macOS + BlackHole
python live_transcribe.py --device-name BlackHole
```

종료는 `Ctrl+C`. 실행 중 인식된 문장은 터미널에 `[HH:MM:SS] 인식된 텍스트` 형태로 계속 출력되고,
동시에 같은 내용이 지정한 txt 파일에 이어서 저장됩니다(비정상 종료돼도 그때까지 내용은 남습니다).

## 4. 동작 원리 (요약)

1. `soundcard`로 스피커 loopback을 0.1초 단위로 계속 읽습니다.
2. 소리 크기(RMS)로 "말하는 구간"을 감지해서, 무음이 일정 시간(`--silence-sec`, 기본 0.7초) 이어지면
   그 구간을 하나의 발화로 잘라냅니다(최대 길이 `--max-sec`로 제한).
3. 잘라낸 오디오 조각을 큐에 넣고, 별도 스레드에서 faster-whisper로 순차 변환합니다.
4. 결과를 화면 출력 + 파일 append.

캡처와 STT를 스레드로 분리해 놓았기 때문에, 변환이 조금 느려도(예: CPU + medium 모델) 오디오 캡처
자체는 끊기지 않고 대기열에 쌓였다가 순서대로 처리됩니다. 다만 실시간성을 원하면 `--model small`
이하 + CPU, 또는 GPU(`--device cuda`) 사용을 권장합니다.

## 5. 주요 옵션 튜닝

- 주변 소음이 있어서 무음 판정이 잘 안 되면 `--silence-thresh` 값을 올려보세요(기본 0.003).
- 문장이 너무 일찍/늦게 끊긴다면 `--silence-sec`(끊는 민감도), `--max-sec`(최대 길이)를 조절하세요.
- 정확도가 부족하면 `--model` 을 `small` → `medium` → `large-v3` 순으로 올리세요(느려지는 대신 정확해짐).
