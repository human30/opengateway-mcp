[English](README.md) | **한국어**

# OpenGateway MCP

[OpenGateway](https://opengateway.ai/) 키 하나로 다른 모델에게 묻기, 음성 만들기와 받아쓰기, 이미지, 영상, 디시전, 임베딩, 잔액 조회까지 하는 MCP 서버예요. Antigravity 플러그인으로 바로 설치되고, stdio MCP를 쓰는 다른 앱에서도 돼요.

> OpenGateway 소개: https://opengateway.ai/?ref=EY8ZB6QM — 이 링크는 추천(레퍼럴) 링크예요. 내 쉐어는 0%이고, 레퍼러가 100% 가져가는 코드예요.

- 로컬에서는 내 컴퓨터에서 stdio로만 돌아요. 내 키를 가져오는 공개 호스팅
  엔드포인트도 있어요(아래 참고). 그 서버는 자기 키를 갖고 있지 않아요.
- Python 3.9 이상만 있으면 되고, 더 설치하는 패키지가 없어요.
- OpenGateway의 공식 제품이 아니에요.

## Antigravity에 설치하기

1. 터미널에서 내려받아 설치해요.

   ```bash
   git clone https://github.com/human30/opengateway-mcp ~/opengateway-mcp
   agy plugin install ~/opengateway-mcp
   ```

2. Antigravity의 **Plugins > Installed**에서 OpenGateway를 켜고, 뜨는 창에 OpenGateway API 키를 넣어요. 키를 채팅에 붙여 넣지는 마세요.
3. 새 대화에서 "OpenGateway 잔액 알려줘"라고 해보세요. 무료 조회예요.

`agy` 명령이 없으면 1번 대신 폴더를 바로 넣어도 돼요.

```bash
git clone https://github.com/human30/opengateway-mcp ~/.gemini/config/plugins/opengateway
```

업데이트할 때는 `git -C ~/opengateway-mcp pull`을 하고 설치 명령을 다시 실행해요. Windows에서 `python3` 명령이 없으면 `mcp_config.json`의 `python3`를 `python`으로 바꿔요.

Antigravity는 기본으로 도구를 쓸 때마다 물어봐요. 무료 조회만 묻지 않게 하려면 그 도구들만 허용해 두세요.

## 할 수 있는 일

모든 비용은 내 OpenGateway 잔액에서 나가요. 가격은 2026-12-26에 (`opengateway_chat`은 2026-12-29에) OpenGateway의 모델 페이지에서 본 값이라 바뀔 수 있어요.

| 하고 싶은 일 | 도구 | 비용 |
| --- | --- | --- |
| 모델 하나나 여러 개에 묻기 (이미지, 텍스트 파일, 웹 검색 가능) | `opengateway_chat` | 토큰당. 기본 모델 `deepseek/deepseek-v4.1-flash-eco`는 100만 토큰에 입력 $0.03, 출력 $0.12 (90% 할인 중이고 정가는 $0.30, $1.20). 웹 검색은 한 번에 기본 모델 $0.007, GPT-6 Luna $0.010이 더 들어요 |
| 글을 음성으로 | `opengateway_text_to_speech` | 100만 자에 $10 |
| 녹음을 글로 | `opengateway_transcribe` | 1분에 $0.002 |
| 이미지 만들기, 고치기 | `opengateway_generate_image`, `opengateway_edit_image` | 기본 모델은 장당 $0.010 |
| 영상 만들기 (4~15초) | `opengateway_start_video`, `opengateway_video_status` | 1초에 480p $0.038, 768p $0.08, 2K $0.13 |
| 디시전 (예/아니요 확률, 고르기, 점수) | `opengateway_decide` | 토큰당, 아주 쌈 |
| 임베딩, 질문에 맞는 글 순위 | `opengateway_embed` | 토큰당 |
| 잔액, 모델과 가격, 답변 하나의 실제 비용 | `opengateway_credits`, `opengateway_models`, `opengateway_generation_cost` | 무료 |

**모델이 막히면 다른 모델이 답해요.** `opengateway_chat`은 GPT-6 Luna, 그다음 Claude Haiku 5.5로 넘어가요. 둘 다 100만 토큰에 입력 $0.10, 출력 $0.50이라 기본 모델보다 3~4배 비싸요. 어느 모델이 얼마에 답했는지 답변에 나와요. 웹 검색은 GPT-6 Luna로만 넘어가요. Claude Haiku 페이지에는 검색 가격이 없거든요. 모델이 거절됐을 때만 넘어가고, 요청 자체가 거절되면 넘어가지 않아요. 모델 이름을 잘못 쓰면 비슷한 이름을 알려주고 멈춰요. 넘어가지 않게 하려면 "이 모델로만"이라고 말하거나 `OPENGATEWAY_CHAT_FALLBACKS`를 `none`으로 두세요.

**여러 모델에 한꺼번에 물을 수 있어요.** "GPT-6 Luna랑 Claude Haiku에 같이 물어보고 비교해줘"라고 하면 다섯 개까지 동시에 답하고, 답이 차례로 나와요. 모델마다 돈이 들고, 결과에 합계가 나와요. 가격을 모르는 모델이나 웹 검색이 끼어 있으면 알려진 만큼의 소계와 빠진 비용을 함께 알려줘요. 하나가 실패해도 나머지 답은 받아요. 이때는 막힌 모델 대신 다른 모델이 답하지 않아요.

**대화를 이어 갈 수 있어요.** "그 모델한테 이어서 물어봐"라고 하면 앞의 질문과 답을 새 질문과 함께 다시 보내요. 모델은 스스로 기억하지 못하거든요. 그래서 길어질수록 입력이 늘지만, 모델의 캐시에 남아 있는 앞부분은 더 싸요. OpenGateway 문서에는 캐시가 5분 간다고 돼 있고, 2026-12-25에 재 보니 Eco는 58분 뒤에도 남아 있었어요. 캐시에서 읽은 토큰 수는 결과에 나와요. 모델이나 생각 수준, 웹 검색 여부를 바꾸면 캐시는 처음부터 다시 쌓여요. 대화는 내 컴퓨터에 24시간 보관해요. 자세한 건 [아래](#돈과-파일을-지키는-방법)에 있어요.

**가격을 먼저 볼 수 있어요.** "가격만 알려줘"라고 하면 돈이 드는 모든 도구가 아무것도 보내지 않고 가격만 알려줘요(`estimate_only`). 채팅은 답의 길이를 미리 알 수 없어서 입력 가격만 어림하고, 토큰 한도를 정하면 가장 비쌀 때 얼마인지도 보여줘요. 여러 모델에 물을 때는 합계가 나와요. 캐시에서 얼마나 읽을지는 보내기 전에는 알 수 없어서, 대화를 이어 갈 때는 캐시가 없다고 보고 계산해요.

**라이브(실시간 음성 대화)는 안 돼요.** OpenGateway의 모델 목록과 API 문서에 실시간 엔드포인트가 없어요. 받아쓰기, 채팅, 음성 만들기를 차례로 이으면 한 번씩 주고받는 대화는 되지만 라이브는 아니에요.

## 돈과 파일을 지키는 방법

- **결제 여부가 불확실하면 다시 보내지 않아요.** 시작 전에 거절됐다는 답이 분명할 때만 자동으로 다시 시도해요. 연결이 끊기거나 답이 이상하면 이미 결제됐을 수 있으니 먼저 OpenGateway에서 내역을 확인하세요.
- **취소하면 다음 결제는 멈춰요.** 이미 보낸 요청의 답은 서버가 살아 있는 동안 끝까지 받아요. 같은 서버에서 한 시간 안에 같은 요청을 하면 아직 전달하지 않은 결과를 돌려줘요. 영상 이외의 도구는 서버를 다시 켜면 이 기록이 사라져요.
- **영상은 보내기 전에 주문을 기록해요.** 같은 컴퓨터에서 데이터 폴더, API 주소, 키가 같으면 여러 앱에서 동시에 주문해도 같은 영상은 한 번만 보내요. 기본값을 포함한 설정, 설명, 입력 사진의 내용이 같으면 24시간 동안 중복을 막아요. 새로 결제해서 한 편 더 만들 때만 `new_take=true`를 써요.
- **진짜 미디어 파일만 올려요.** 이미지, 오디오, 영상은 이름이 아니라 내용을 봐요. 키 파일이나 `.env`는 이름을 바꿔도 안 나가요.
- **텍스트 파일은 비밀이 있는지 확인해요.** `opengateway_chat`의 `files`에는 합쳐서 4 MiB까지 어떤 텍스트든 넣을 수 있어요. 키 파일, `.env`, 인증 정보 파일, `.ssh`나 `.config` 같은 폴더, 개인 키나 내 OpenGateway 키가 들어 있는 글은 거절해요. 평범한 문서 속 비밀번호는 알아보지 못하니 넘기기 전에 확인하세요.
- **대화는 내 컴퓨터에만 보관해요.** 이어서 물을 수 있게 질문, 이미지, 답을 플러그인 데이터 폴더 안 `conversations`에 나만 읽을 수 있게 저장하고, 마지막 답에서 24시간이 지나면 지워요. 지우는 건 그 뒤에 서버가 켜지거나 채팅할 때예요. `OPENGATEWAY_KEEP_CHATS=off`로 두면 아무것도 저장하지 않아요.
- **있던 파일은 덮어쓰지 않아요.** 시스템 폴더와 `.ssh` 같은 폴더에도 저장하지 않아요.
- **키는 OpenGateway에만 보내요.** 로그, 답변, 저장 파일에는 남기지 않고, 영상 파일이 다른 서버에 있으면 그쪽에는 키를 빼고 요청해요.

결과는 플러그인의 데이터 폴더 안 `outputs`에 저장되고, 답변에 전체 경로가 나와요. 작업 폴더에 받고 싶으면 그렇게 말하면 돼요.

### 영상 주문을 이어서 받으려면

`opengateway_video_status`를 인자 없이 부르면 최근 주문 10건이 나와요. `job_id`를 넣어 다시 받는 건 무료예요. `unconfirmed`는 주문을 보냈는지, 결제됐는지 아직 모른다는 뜻이에요. 표시된 임시 번호로는 영상을 받을 수 없어요. 주문 도중 앱을 껐다면 내역을 확인한 뒤에만 다시 주문하세요.

주문 기록은 `PLUGIN_DATA`(기본 `~/.opengateway-mcp`) 아래 `jobs`에 SQLite로 저장해요. 키와 API 주소가 달라지면 목록과 중복 확인 범위도 달라져요. 예전 JSON 기록은 어느 키의 주문인지 몰라서 목록에 넣지 않고 하루 동안 중복 여부만 확인해요. 예전 작업 번호가 있다면 원래 키로 조회하세요. 기록을 지우거나 다른 컴퓨터에서 주문하면 중복을 막을 수 없어요.

## 다른 앱에서 쓰기

stdio MCP를 지원하는 앱이면 이렇게 넣어요.

```json
{
  "mcpServers": {
    "opengateway": {
      "command": "python3",
      "args": ["/내려받은/경로/opengateway-mcp/scripts/server.py"],
      "env": { "OPENGATEWAY_API_KEY": "여기에 키" }
    }
  }
}
```

도구 하나를 60초만 기다리는 앱이 많아서, 시간 제한 설정이 있으면 10분으로 늘려 두는 게 좋아요.

| 환경 변수 | 뜻 |
| --- | --- |
| `OPENGATEWAY_API_KEY` | 필수. 모델 목록만 키 없이 볼 수 있어요. |
| `OPENGATEWAY_OUTPUT_DIR` | 결과를 저장할 폴더. 기본은 `~/.opengateway-mcp/outputs`. |
| `OPENGATEWAY_CHAT_MODEL`, `OPENGATEWAY_IMAGE_MODEL` | 기본 모델. |
| `OPENGATEWAY_CHAT_FALLBACKS` | 채팅 모델이 막혔을 때 답할 모델. 모델 ID를 쉼표로 구분하거나 `none`. |
| `OPENGATEWAY_KEEP_CHATS` | `off`면 대화를 저장하지 않아요. 대신 이어서 물을 수 없어요. |
| `OPENGATEWAY_BASE_URL` | 다른 주소를 쓸 때만. |

## 호스팅 엔드포인트 (내 키 가져오기)

공개 인스턴스가 `https://og-mcp.vamp.workers.dev/mcp`에서 Cloudflare Worker로 돌아요
(Streamable HTTP, 소스는 `worker/`). 집 서버는 안 거쳐요. 이 서버는
**자기 OpenGateway 키를 갖고 있지 않아요.** 요청마다 자기 키를 보내면 그 키의 잔액에서
나가죠. 키 없는 도구 호출은 거절되고, 탐색(`initialize`, `tools/list`)은 키 없이 돼요.

```json
{
  "mcpServers": {
    "opengateway": {
      "url": "https://og-mcp.vamp.workers.dev/mcp",
      "headers": { "Authorization": "Bearer 여기에 키" }
    }
  }
}
```

Bearer 헤더 대신 `X-OpenGateway-Key: <키>`도 돼요. 키는 메모리에만 있고 로그나 파일에
남지 않으며, `apis.opengateway.ai`에만 보내요. 호스팅 서버에서는 파일 경로가 없어요.
미디어는 base64 data URL로 넣고 결과(글, 음성, 이미지, 영상, 임베딩)는 인라인으로
돌아오니 `save_to`와 `files`는 쓸 수 없어요. 대화도 저장하지 않아서 `conversation`도 안 돼요.
웹 검색, 여러 모델에 한꺼번에 묻기, 모델 자동 전환을 포함한 나머지는 똑같이 돼요. IP별 속도 제한이 있어요.

OAuth만 받는 클라이언트(Gemini 웹 커스텀 앱, ChatGPT·Claude 웹 커넥터)는 같은
주소에 OAuth로 연결할 수 있어요. `https://og-mcp.vamp.workers.dev/mcp`를 커스텀
커넥터/앱으로 추가하고, 승인 페이지가 열리면 본인의 OpenGateway API 키를 한 번만
넣으세요. 키는 발급되는 토큰 안에 암호화돼 들어가고 서버에 저장되지 않으며, 모든
호출은 그 키로 과금돼요. 연결을 끊으려면 OpenGateway에서 키를 폐기하세요.

직접 호스팅하려면 `worker/`를 Wrangler로 배포하거나, Python 서버를 같은 방식으로
돌리세요:

```bash
python3 scripts/server.py --http --host 127.0.0.1 --port 8317
```

호스팅 모드는 환경의 `OPENGATEWAY_API_KEY`와 `OPENGATEWAY_BASE_URL`을 무시하니 서버
환경에 남은 키가 쓰이는 일은 없어요. 로컬 stdio 사용은 그대로예요.

## 코드

`scripts/opengateway_mcp`에 있어요. `mcp_stdio.py`(MCP 프로토콜), `web.py`(HTTP), `files.py`(파일 보호), `once.py`(이중 결제 방지), `jobs.py`(작업 기록)는 OpenGateway를 몰라서 다른 MCP 서버로 그대로 복사할 수 있어요. `api.py`(요청과 가격), `chat.py`(채팅 요청, 모델 자동 전환, 웹 검색), `talks.py`(이어 갈 대화), `schemas.py`(도구 설명과 입력 형식), `tools.py`(도구 실행), `hosted.py`(호스팅 서버에서 달라지는 도구 설명), `video_orders.py`(영상 주문과 복구)는 OpenGateway 전용이에요.

```bash
python3 -m unittest discover -s tests
node --test tests/worker.test.mjs tests/worker-oauth.test.mjs
```

테스트는 가짜 서버만 써서 돈이 들지 않아요. MCP는 2024-11-05부터 2025-11-25까지의 연결 방식과 2026-07-28의 새 방식을 모두 지원해요.

MIT License.
