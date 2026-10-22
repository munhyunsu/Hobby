
import os
from openai import OpenAI, OpenAIError

# 1. python-dotenv 패키지가 있다면 .env 로드
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# 2. 환경 변수에서 API 키 가져오기
API_KEY = os.getenv("OPENAI_API_KEY")
MODEL = os.getenv("OPENAI_MODEL", "gpt-5-mini")

# 3. dotenv가 없거나 환경 변수가 없으면 .env 직접 파싱
if not API_KEY and os.path.exists(".env"):
    with open(".env", "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.startswith("OPENAI_API_KEY="):
                API_KEY = (
                    line.split("=", 1)[1]
                    .strip()
                    .strip('"')
                    .strip("'")
                )
            elif line.startswith("OPENAI_MODEL="):
                MODEL = (
                    line.split("=", 1)[1]
                    .strip()
                    .strip('"')
                    .strip("'")
                )

# API 키 유효성 체크
if not API_KEY or API_KEY == "YOUR_ACTUAL_API_KEY_HERE":
    raise ValueError(
        "❌ .env 파일에 올바른 OPENAI_API_KEY를 입력해 주세요."
    )

try:
    # 클라이언트 초기화
    client = OpenAI(api_key=API_KEY, timeout=30.0)

    # [1/3] 기본 API 연결 및 Responses API 테스트
    print(f"🔄 [1/3] Responses API 연결 확인 중... ({MODEL})")

    response1 = client.responses.create(
        model=MODEL,
        input=(
            "API 키 테스트입니다. "
            "내 이름은 홍길동입니다. "
            "'정상 동작 중'이라고 답변해 주세요."
        ),
        store=True,
    )

    if response1.status != "completed":
        raise RuntimeError(
            f"첫 번째 응답이 완료되지 않았습니다: {response1.status}"
        )

    response_id = response1.id

    print("✅ Responses API 연결 성공!")
    print(f"   모델: {response1.model}")
    print(f"   응답: {response1.output_text.strip()}")
    print(f"   Response ID: {response_id}\n")

    # [2/3] Response ID로 이전 응답 조회
    print("🔄 [2/3] Response ID 조회 테스트 중...")

    retrieved = client.responses.retrieve(
        response_id=response_id
    )

    if retrieved.id != response_id:
        raise RuntimeError("조회된 Response ID가 일치하지 않습니다.")

    print("✅ Response ID 조회 성공!")
    print(f"   Response ID: {retrieved.id}")
    print(f"   상태: {retrieved.status}")
    print(f"   저장된 응답: {retrieved.output_text.strip()}\n")

    # [3/3] previous_response_id를 통한 대화 연결
    print("🔄 [3/3] 이전 대화 맥락 유지 테스트 중...")

    response2 = client.responses.create(
        model=MODEL,
        previous_response_id=response_id,
        input=(
            "앞서 내가 알려준 내 이름은 무엇인가요? "
            "이름만 답변해 주세요."
        ),
        store=True,
    )

    if response2.status != "completed":
        raise RuntimeError(
            f"두 번째 응답이 완료되지 않았습니다: {response2.status}"
        )

    answer = response2.output_text.strip()

    print("✅ previous_response_id 요청 성공!")
    print(f"   이전 Response ID: {response_id}")
    print(f"   새로운 Response ID: {response2.id}")
    print(f"   모델 응답: {answer}")

    if "홍길동" not in answer:
        raise RuntimeError(
            "대화 연결 요청은 성공했지만 이전 이름을 기억하지 못했습니다."
        )

    print("✅ 이전 대화 맥락 유지 확인!")

    # 최종 결과
    print("\n" + "=" * 50)
    print("🎉 OpenAI API 모든 테스트 통과!")
    print(f"✅ API 인증 및 텍스트 생성: 정상")
    print(f"✅ Response ID 조회: 정상")
    print(f"✅ previous_response_id 대화 연결: 정상")
    print("=" * 50)

    if response1.usage and response2.usage:
        total_input = (
            response1.usage.input_tokens
            + response2.usage.input_tokens
        )
        total_output = (
            response1.usage.output_tokens
            + response2.usage.output_tokens
        )

        print(f"\n📊 토큰 사용량")
        print(f"   Input: {total_input:,}")
        print(f"   Output: {total_output:,}")
        print(f"   Total: {total_input + total_output:,}")

except OpenAIError as e:
    print("\n❌ OpenAI API 테스트 실패!")
    print(f"오류 유형: {type(e).__name__}")
    print(f"오류 메시지: {e}")

except Exception as e:
    print("\n❌ 테스트 실패!")
    print(f"오류 유형: {type(e).__name__}")
    print(f"오류 메시지: {e}")

