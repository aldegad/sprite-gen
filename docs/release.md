# 릴리즈 — 태그를 push 하고, 레인이 빌드한 것으로 릴리즈 페이지를 낸다

> Owns: How a vX.Y.Z tag becomes a release page, the gates a release passes (the Linux lane on GitHub-hosted runners, every test but RIFE's; the GPU lane on the maintainer's NVIDIA host, RIFE's tests where a change reaches them), the gates block of the release page, a patch release on an older tag (hotfix) and its Latest, what the lane builds and the publisher attaches, and what stays manual · Index: [docs/README.md](README.md)

릴리즈 페이지는 손으로 만들지 않는다. `vX.Y.Z` 태그를 push 한 뒤 `scripts/release_publish.py` 가
그 태그의 `CHANGELOG.md` 절을 본문으로 페이지를 만든다. 사람이 `gh release create` 의 인자를
기억할 필요가 없게 하는 것이 목적이다 — v2.5.3 이 태그·CHANGELOG·README 까지 올라간 채 릴리즈
페이지만 빠져서, 릴리즈 목록에는 v2.5.2 가 Latest 로 남아 있었던 적이 있다.

push 나 PR 마다 도는 CI 는 없고, 이 레포에는 워크플로가 없다. 릴리즈가 지나는 문은 둘이다.

- **리눅스 레인** — `scripts/linux_lane.sh`. 메인테이너가 잴 커밋의 SHA 를 넣어 손으로 시작하는 워크플로가 GitHub
  호스트 표준 러너(ubuntu x86-64, GPU 없음)에서 돌린다 — [aldegad/sprite-gen-lane](https://github.com/aldegad/sprite-gen-lane)
  의 `linux-lane.yml` 이다. 그 레포는 공개 클론으로 커밋을 받을 뿐 비밀값도, 잡 토큰의 권한도 없다. RIFE 의
  시험을 뺀 모든 시험을 릴리즈마다 돌고, wheel·sdist 를 빌드한다.
- **GPU 레인** — `scripts/cuda_lane.py`. 메인테이너의 NVIDIA GPU 호스트에서 RIFE 의 시험(`real_rife`, `torch_rife`, `rife_pinned`)을
  돈다. 바뀐 파일이 그 시험에 닿는 릴리즈에서만 돌고(`scripts/release_gates.py` 의 표, 아래 "무엇이 바뀌면 GPU 레인이
  도나"), 돌지 않은 릴리즈는 릴리즈 페이지에 그렇게 적힌다(아래 "Gates 칸").

페이지를 내는 기계는 아무것도 빌드하지 않고 레인이 만든 것을 붙인다.

## 리눅스 레인 — 몫 여섯을 나란히

워크플로의 한 실행은 `suite` 잡 여섯이다. 잡마다 `scripts/linux_lane.sh --shard K/6` 로 시험의 한 몫을 돈다:
`tests/conftest.py` 가 시험마다 그 id 의 sha256 으로 몫 하나에 넣으므로, 여섯 몫을 합치면 모든 시험을 한 번씩
돈다(`tests/release/test_fast_bundle.py` 가 본다). 잡 안에서는 그 몫을 러너의 프로세서마다 나눠 돈다(pytest-xdist,
`pytest -n auto --dist loadfile`). 파일째 한 일꾼에 주므로, 모듈이 한 번 만들어 여러 시험이 읽는 것(모듈
픽스처)은 몫마다 한 번 만든다. 그것이 몇 분짜리면(얼굴 팩) 그 모듈에 `one_share` 표시를 달아 모듈째 한 몫에 둔다:
그러면 한 실행에 한 번 만든다. 일꾼마다 따로 만들면 일꾼 수만큼, 그것도 저마다 모든 프로세서로 만든다(네 일꾼이
한꺼번에 만든 몫에서는 저마다 5분을 넘겼다). 같은 실행의 여섯 `suite` 잡이 모두 초록이면(뒤따르는 `verdict` 잡도 초록이다) 그 커밋은 리눅스
레인을 통과한 것이다. 몫이 넷일 때는 얼굴 팩을 맡은 몫이 느린 러너에 걸리면 벽시계가 10분에 닿았다(9분 56초). 그래서 여섯으로
나눈다. `-f artifact=true` 로 돌리면 여섯 몫이 모두 통과한 뒤 `package` 잡이 그 커밋을 패키징한다(아래
"한 묶음" 4).

레인은 RIFE 가 닿는 곳이 하나도 없는 상태로 돈다: `SPRITE_GEN_RIFE` 가 설정돼 있거나 PATH 에 rife-ncnn-vulkan 이
있으면 시작하지 않고, 엔진이 찾는 사용자 데이터 디렉터리를 비운다. 그래서 `real_rife`·`torch_rife` 가 붙은 시험은
그 이유로 건너뛰고, `rife_pinned` 가 붙은 시험은 건너뛰지 않고 바이너리 호출 0 으로 고정된 채 돈다. 러너에는 GPU 가 없어, 그 시험들을 CPU 의 Vulkan 드라이버(Mesa llvmpipe)에서 돌리던 때는 그것이
한 실행의 거의 전부를 차지했다.

`scripts/linux_lane.sh` 는 `pytest` 호출마다 `--full` 을 전달해 모든 시험을 실행한다(GPU 레인도 같다). 일반
`pytest` 실행은 `pyproject.toml` 에 등록된 `slow` 표시 시험을 `tests/conftest.py` 가 실행 대상에서 제외하는 빠른
묶음이다. 그러니 빠른 묶음이 건너뛰는 시험(`slow`)은 리눅스 레인이 돌고, RIFE 의 시험은 GPU 레인이 돈다 — 표시만
붙고 어느 문에서도 돌지 않는 시험은 없다. `tests/release/test_fast_bundle.py` 는 레인의 각 `pytest` 호출에
`--full` 이 있는지 확인한다.

같은 픽셀이라도 zlib 차이로 리눅스와 macOS에서 PNG 파일 바이트가 달라 macOS에서 파일 바이트를 재서 박은 시험이 리눅스 레인에서 아무것도 안 바뀐 채 실패한 적이 있으므로, 기계 사이에 고정하는 sha256 값은 출력 파일의 바이트가 아니라 `tests/picture_digest.py`의 `picture_digest`를 써서 디코딩한 그림(모든 프레임을 RGBA로 디코딩한 픽셀과 각 프레임의 크기, 프레임 개수)으로 박는다. 손실 압축 파일(JPEG, 손실 WebP)은 디코더 빌드에 따라 픽셀도 달라질 수 있으니 값을 박지 말고 같은 실행 안에서 만든 짝과 비교한다.

실제 rife-ncnn-vulkan 을 돌리는 시험은 `real_rife` 표시를 단다(`pyproject.toml` 이 등록하고,
`tests/conftest.py` 가 RIFE 를 못 찾으면 그 표시가 붙은 시험을 건너뛴다). 리눅스 레인(`--rife-unmeasured`)에서는
그 시험들이 이 이유로 건너뛰고, GPU 레인은 `sprite-gen rife install`(그 확인 프레임)과 스위트 전체에서
`real_rife`, `torch_rife`, `rife_pinned` 가 붙은 시험(`pytest --full -m "real_rife or torch_rife or rife_pinned"`)을
돈다 — 하나라도 건너뛰거나, 표시된 시험이 없으면 실패다. 그래서 새 실제-RIFE 시험은 표시만 붙이면 GPU 레인이 저절로
걷는다. 바이너리의 호출 수를 `as_pinned` 로 고정하는 시험은 `rife_pinned` 를 단다. 그 시험은 바이너리를 못 찾으면
호출 0 으로 고정되어 건너뛰지 않고 통과하므로(리눅스 레인), 바이너리의 호출 수는 GPU 레인에서만 잰다.
`as_pinned` 에 닿는 시험(본문에서든 모듈의 도우미나 픽스처를 거쳐서든)마다 그 표시가 있는지, 표시가 붙은
시험마다 `as_pinned` 에 닿는지를 `tests/release/test_rife_pinned.py` 가 본다.

컷의 기본 채움(`--fill-held auto`)으로 바이너리에 닿고 CPU 의 Vulkan 드라이버에서 기본 120 s 제한을 넘길 만큼 자주 실행하는 시험은 `real_rife` 표시 여부와 관계없이 긴 바이너리 시험처럼 `@pytest.mark.timeout(900)` 과 바이너리 호출 수 주석을 달고 `tests/conftest.py` 의 `as_pinned` 로 요청하는 RIFE 실행 수를 모델별로 고정한다(바이너리를 못 찾으면 호출 수를 0 으로, 즉 호출이 없는 것으로 고정하며, 이는 이전에 `rife_located()` 가 거짓일 때와 같다). `as_pinned` 는 고정값을 int 로 받으면 정확한 수로, `(floor, top)` 쌍으로 받으면 양 끝을 포함하여 floor 부터 top 까지로 고정하고, 고정값은 모델 이름을 키로 한 dict 로 모델별로 주거나 모든 모델에 같게 줄 수 있으며, 이 읽기 방식은 `tests/release/test_rife_pins.py` 가 고정한다. rife-v4.6 은 전처럼 정확한 수로 고정하고, rife-v4.25 만 두 끝 사이로 고정하며, 다른 모델에 쌍을 주면 ValueError 로 거부한다. 전에는 rife-v4.25 를 고정값 이하로만 고정했는데, 보간을 건너뛰는 변경(호출이 없거나 너무 적은 경우)도 그대로 통과한다는 검토 지적이 있어 지금은 하한과 상한 사이로 고정한다. 하한은 어느 프레임도 다른 분수에서 다시 만들지 않을 때 컷이 하는 호출 수로, 컷이 요청하는 프레임 하나마다 제때에 한 번씩 요청하는 두 번의 호출이다. 상한은 Apple GPU 와 llvmpipe(CPU 의 Vulkan 드라이버, 전에 리눅스 레인이 RIFE 를 돌리던 곳)에서 잰 수 가운데 큰 쪽이다. GPU 레인의 NVIDIA Vulkan 에서 잰 수는 아직 이 상한에 들어 있지 않다: GPU 레인이 `rife_pinned` 시험을 돌 때 재어, 넘는 건은 그 수로 상한을 고친다. rife-v4.25 를 범위로 두는 까닭은 증강 없이 float16 으로 실행하여 프레임이 GPU 의 연산에 따라 달라지고, 그에 따라 거부되어 다른 분수에서 다시 만드는 프레임도 달라지기 때문이다. 하한은 컷이 요청하는 프레임을 세는 것이지, 채우려고 나선 유지 구간의 모든 셀을 세는 것이 아니다. 다시 시도할 분수가 남지 않은 채 거부된 프레임은 그 구간의 채움을 끝내며, 네 건에서는 그래서 컷이 셀마다 한 프레임씩 만들 때보다 바이너리를 적게 호출한다. 고정된 35 건을 두 기계에서 실행하여 그 중 24 건이 바이너리에 닿았고, 모든 건에서 두 기계가 같은 수의 프레임을 제때에 요청하여 하한은 건마다 하나의 수이며, 합성 걷기 하나에서 바이너리가 Apple GPU 에서는 8 번, llvmpipe 에서는 10 번 호출된 것 외에는 두 기계의 수가 같았고, 24 건 중 9 건은 어느 프레임도 다시 만들지 않아 하한과 상한이 같으므로 정확한 수로 고정되며, rife-v4.6 은 잰 모든 기계에서 수가 같았다. 바이너리를 몇 번만 실행하고 기본 제한 안에서 여유 있게 끝나는 시험은 둘 다 두지 않는다. 고정의 목적은 그대로다. CPU 의 Vulkan 드라이버에서는 실행 하나에 몇 초씩 걸리므로, 실행을 더 요구하는 변경이 시간 초과가 아니라 호출 수에서 걸린다. 지금은 프레임을 더 적게 요청하는 변경도 호출 수에서 걸린다.

RIFE 의 torch 백엔드(`SPRITE_GEN_RIFE_BACKEND=torch`, docs/loop-repair.md 1절)를 돌리는 시험은
`torch_rife` 표시를 단다(`pyproject.toml` 이 등록한다). `tests/conftest.py` 는 PyTorch 가 import 되지
않거나, `rife.locate_model()` 이 모델을 못 찾거나, `SPRITE_GEN_RIFE_DEVICE` 가 이름 댄 장치가
없으면(기본 cuda 인데 CUDA 가 없으면) 그 표시가 붙은 시험을 건너뛴다. 리눅스 레인은 PyTorch 를 깔지 않고, 이
시험들은 GPU 레인이 CUDA 로 돈다. `real_rife` 와 `torch_rife` 가 함께 붙은 시험(같은 기계의 바이너리와 torch 판의
판정 비교)도 GPU 레인이 두 백엔드를 나란히 두고 돈다. 리눅스 레인에서는 `torch_rife` 가 붙은 시험도 RIFE 때문에
건너뛸 수 있는 것으로 친다. `tests/release/test_lane_rife_collection.py` 의 표시 검사도 두 표시를 같이 받는다.

표시 없이 RIFE 가 없을 때 건너뛰거나 모이지 않는 시험은 두 레인 어느 쪽도 재지 않는다. 그래서 리눅스 레인은
시험을 `pytest --full --rife-unmeasured` 로 돌리고, 그 실행에서 건너뛴 것마다 — skip 표시로든, fixture 나 시험
본문에서든, 파일째 import 에서든 — `tests/conftest.py` 가 `real_rife`·`torch_rife` 표시를 본다. 표시가 없고, 같은
파일의 `NOT_RIFE_SKIPS` 가 RIFE 가 아닌 이유(레인이 주지 않는 입력)로 건너뛴다고 이름 대지도 않았으면, 그 결과를
실패로 바꿔 시험의 이름을 댄다. RIFE 가 없으면 아예 모이지 않는 시험은 그 실행에 보이지 않으므로,
`tests/release/test_lane_rife_collection.py` 가 스위트를 RIFE 가 있는 척하는 대역을 둔 채 한 번, 없는 채 한 번 모아,
모이는지나 skip 표시의 판정이 갈리는 시험마다 표시를 요구하고 없으면 그 이름을 대고 실패한다.

## GPU 레인 — RIFE 의 시험을 NVIDIA 호스트에서

`scripts/cuda_lane.py` 는 메인테이너의 NVIDIA GPU 호스트에서 RIFE 의 시험을 돈다: 바이너리는 그 호스트의 Vulkan
으로, torch 판은 CUDA 로. 표준 라이브러리만 쓴다. `pack` 은 한 기계에서, 나머지는 호스트에서 돌고, 호스트에서의
호출 하나하나는 원격 장비를 잡아 두는 10분 안에 끝난다:

```bash
# safedeps 가 있는 기계에서, 잴 커밋을 체크아웃한 트리(커밋되지 않은 변경이 없는)로
.venv/bin/python scripts/cuda_lane.py pack --requirements <목록> --out <빈 디렉터리> [--host-spec <생태계>:<이름>@<버전> ...]
# 그 디렉터리를 호스트로 옮긴 뒤, 호스트에서 Python 3.14 로
python -I <디렉터리>/cuda_lane.py prepare --pack <디렉터리> [--wheels <PyPI 에 없는 휠의 디렉터리>] [--rife-zip <zip>] [--tools <디렉터리>]
python -I <디렉터리>/cuda_lane.py test --pack <디렉터리> --chunk K/N [--budget <초>] [--leave <시험> ...]   # K = 1..N 마다 한 번
python -I <디렉터리>/cuda_lane.py test --pack <디렉터리> --alone <시험> [--limit <초>]   # 토막이 남긴 시험마다
python -I <디렉터리>/cuda_lane.py verdict --pack <디렉터리> --chunks N
```

GPU 레인은 손으로만 시작한다. 이 레포에는 워크플로가 없고, 이 레포와 aldegad/sprite-gen-lane 어디에도 자체
러너(self-hosted runner)가 없다. 호스트에서 도는 것은 메인테이너가 잴 커밋을 체크아웃해 `pack` 한 디렉터리뿐이므로,
바깥 사람의 PR 이나 포크가 이 호스트에서 코드를 돌리게 할 길이 없다.

목록은 호스트가 깔 패키지 전부를 한 줄에 하나씩 `이름==버전 --hash=sha256:<값>` 으로 적은 것이다(백슬래시로 줄을
이어도 된다). 트리의 `[dev]` 와 PyTorch 2.13.0 CUDA 판의 의존성 닫힘을 호스트의 플랫폼과 Python 3.14 에 맞춰
적는다. 리눅스 호스트라면 PyPI 의 `torch==2.13.0`(리눅스 휠이 CUDA 13 판이다)을, 윈도우 호스트라면 PyTorch cu130
인덱스의 `torch==2.13.0+cu130` 을 적는다(PyPI 의 윈도우 휠은 CPU 판이다). PyPI 에 없는 휠은 `--wheels`
디렉터리에 둔다.

`pack` 은 목록의 패키지마다(PyTorch 는 로컬 꼬리표를 뗀 버전으로), 그리고 `--host-spec` 마다(호스트가 레인을 위해
목록 밖에서 까는 것, 예를 들어 윈도우에서 python.org 의 NuGet 패키지를 풀어 쓰는 Python 이면
`nuget:python@3.14.10`) `safedeps check` 를 돌린다. 그 버전 그대로 `clean` 이나 `already_approved` 가 아닌 답,
끝나지 못한 검사(`error`, `check_did_not_finish`), 돌지 못한 safedeps 는 그 자리에서 `pack` 을 멈추고, `pack` 은
아무것도 쓰지 않는다 — 그러면 호스트가 깔 것이 없다. 모든 검사가 통과해야 HEAD 의 트리(`git archive`),
`SOURCE_SHA`, 검사한 목록(`requirements.txt`), 검사마다의 답(`checks.json`), 그 커밋의 `cuda_lane.py` 를 쓴다.
`prepare` 는 `checks.json` 에 목록의 줄마다 통과한 검사가 없거나 목록이 검사한 것과 다르면 아무것도 만들지 않고
멈춘다. 두 멈춤은 `tests/release/test_cuda_lane.py` 가 본다. 시험이 영상을 쓰고 읽는 도구가 없을 때도 아무것도 만들지
않고 멈춘다: 리눅스 레인처럼 `ffmpeg` 와 libwebp 1.5 이상의 `img2webp`(`-exact` 가 있는 것)가 PATH 에 있어야 한다.
`--tools <디렉터리>` 를 주면 그 디렉터리를 PATH 맨 앞에 두고 `prepared.json` 에 적어 토막마다 같게 쓴다. 그러면 호스트의
PATH 를 바꾸지 않고 레인의 디렉터리 안에 둔 도구로 돈다. 찾은 도구의 경로와 `ffmpeg -version` 첫 줄은
`prepared.json` 과 `run.json` 의 `tools` 에 남는다.

`prepare` 는 리눅스 레인이 깨끗한 클론에 까는 것처럼 Python 3.14 의 새 가상 환경을 짓는다. 목록의 휠을 해시를
확인하며 받고, 받은 파일만으로 깔고, 트리를 `pip install -e "src[dev]"` 로(더 받는 것 없이) 깔고, `pip check` 를
돌리고, RIFE 를 `sprite-gen rife install` 로(바이너리와 모델, 그 확인 프레임은 호스트의 Vulkan 에서 바이너리로)
실행의 디렉터리에 둔다. 윈도우는 긴 경로를 켜지 않은 곳에서 260자 이상인 경로를 쓰지 못하고, PyTorch
2.13.0+cu130 휠에는 173자인 이름이 있다. 그래서 `prepare` 는 휠이 쓰는 가장 긴 경로가 가상 환경 아래에 들어가지
않으면 깔기 전에 멈추고 몇 자를 줄여야 하는지 말한다. 호스트의 설정은 바꾸지 않고 디렉터리의 경로를 짧게
잡는다(예를 들어 `<드라이브>:\<짧은 이름>\<SHA 앞 7자>`). 그리고 호스트의 GPU 에서:

- `nvidia-smi` 로 GPU 와 드라이버를, PyTorch 로 CUDA 를 확인한다(PyTorch 가 GPU 를 찾지 못하면 실패다).
- 설치의 확인 프레임을 CUDA 로 만든다(`sprite-gen rife install --backend torch`, `SPRITE_GEN_RIFE_DEVICE=cuda`).
- `real_rife`, `torch_rife`, `rife_pinned` 가 붙은 시험 전부를 모은다(`pytest --collect-only`). 표시된 시험이 없으면 실패다.
  모은 것과 지금까지가 `prepared.json` 과 `logs/` 에 남는다.

시험은 토막으로 돈다. `test --chunk K/N` 은 모은 시험 가운데 몫 K 를(`pytest --shard K/N`, 리눅스 레인이 쓰는 그
나눔) 돈다: 바이너리는 `prepare` 가 깐 것(`SPRITE_GEN_RIFE`)으로, torch 판은 CUDA 로, 둘이 함께 붙은 시험은 두
백엔드를 나란히 두고. 하나라도 실패하거나 건너뛰면 그 토막은 실패다. 토막은 예산(기본 540초) 안에 끝나야 하고,
넘으면 토막이 띄운 프로세스까지 모두 멈추고 실패로 남는다. 어떤 부하에서든 넘으면 넘은 것이다. 그때는 그 토막을 예산 너머로 민 시험을 혼자 돌리고(아래 "혼자 도는 시험") 같은 N 으로 처음부터 다시 나눈다. 토막마다
무엇을 어떻게 돌았는지(pytest 의 `--junitxml` 에서 읽은 시험마다의 결과와 시간)를 `chunk-K-of-N.json` 에 통과든
실패든 남기고, 같은 토막은 한 번만 돈다. 시험 하나가 토막 예산 안에 들 수 없으면 그 시험을 이름으로
남긴다(`--leave`, 나눔의 모든 토막에 같은 것을): pytest 가 그것을 빼고, 토막의 기록이 그 이름을 적는다. 토막이
남긴 시험은 혼자 돌 수 있다(`test --alone <시험>`, 자기 기록 `alone-<이름>.json`). 혼자 도는 판은 한도(`--limit`,
주지 않으면 예산)까지 재고, 넘으면 멈추고 실패다. 예산은 하나(540초)이고, 한도는 혼자 도는 판의 시간을 끝까지 재는
재기 한도이지 받아들인 예산이 아니다. 컷 통째여야만 뜻이 있어 예산 안에 들지 않는 시험은 빼지 않고 이렇게 돌리고, 잰
시간을 그대로 남긴다. 시험이 바이너리 호출 수를
pytest 속성 `rife_calls` 로 남기면(`request.node.user_properties`) 기록이 그것도 적는다. 토막이든 혼자든 시험을
돌릴 때마다 이번 판의 조각 폴더(`CUDA_LANE_PIECES`, 디렉터리의 `pieces/`)와 판의 표식(`CUDA_LANE_RUN`, 커밋과
`prepared.json` 의 sha256)을 건네고, 기록에 시작과 끝 시각(`began`, `ended`)을 적는다. 조각으로 나눠 도는 시험이
그 폴더에 조각을 두고, 이어 읽는 시험이 같은 표식의 조각만 읽는다(아래 "혼자 도는 시험").
`verdict --chunks N` 은 그 나눔의 토막 1..N 이 모두 pack 의 커밋에서 `prepare` 가 지은 환경으로 통과했고, 같은
시험을 남겼고, 혼자 돈 시험마다 그 남긴 것 가운데 하나이며 같은 커밋과 환경에서 통과했고, 조각을 이어 읽는 시험(읽은
조각을 pytest 속성 `joined_from` 으로 남긴다)마다 혼자 돌았고 그 조각이 모두 혼자 돌아 끝난 뒤에 시작했고, 남긴
것 밖의 모은 시험 전부를 한 번씩 돌았을 때만 `run.json` 을 쓴다. 거기에 예산 안에서 돈 시험 수와 예산을 넘겨 혼자 돈 시험 수를 따로,
혼자 돈 시험(시간, 호출 수)과 돌지 않고 남은 시험, 토막들이 말한 혼자 돌 후보를 적는다.
시험을 남긴 실행으로 내는 릴리즈는 그 까닭을 `--gpu-unmeasured` 로 준다(아래 "Gates 칸"). 이 검사들은
`tests/release/test_cuda_lane.py` 가 본다.

### 혼자 도는 시험

혼자서 예산의 삼분의 일(180초, `ALONE_OVER`)을 넘는 시험은 자기 자리를 갖는다. 나눔의 모든 토막이 그 이름을
남기고(`--leave`), 그 시험은 혼자 돈다(`--alone`). 토막 안의 시험이 180초를 넘으면 토막이 그 이름과 시간을 혼자 돌
후보로 말한다(출력 한 줄, `chunk-K-of-N.json` 의 `alone_candidates`, `run.json` 에 모음). 레인은 아무것도 옮기지
않는다. 사람이 아래 표에 이름과 까닭을 더하고, 다음 나눔부터 남긴다.

지금 혼자 도는 시험은 열넷이다(`tests/video/test_rife_cuts.py`, GPU 레인의 호스트 RTX 3060 에서 잰 값). 바이너리로
채우는 공개 컷 셋은 통째로 돌면 예산을 넘거나 턱밑이라 컷마다 조각 셋으로 나눠 돌고, 컷마다 한 시험이 그 조각을
이어 읽는다:

- 조각 `test_a_piece_of_a_public_cut_is_filled_by_the_default_model_from_a_cell_the_filling_starts_again_at[<컷>-<k>of3]`:
  컷의 칸 일부를 바이너리로 채우고, 그 프레임과 기록을 이번 판의 조각 폴더에 둔다.
- 이음 `test_a_public_cut_joined_from_its_pieces_takes_as_many_poses_with_the_default_model_as_measured[<컷>]`: 이번
  판이 둔 조각 셋을 이어, 통째 시험이 보던 것(칸 수, 포즈 범위, pip-jump 가 고른 칸)을 같은 값으로 본다. 바이너리를
  부르지 않는다.

조각의 경계는 채우기가 다시 시작하는 칸이다. 프레임 시각에 떨어지거나 같은 그림을 보이는 두 프레임 사이에 있는 칸은
그 프레임이고 앞 칸에 아무것도 묻지 않으므로(`held_fill.at_times`), 다음 칸이 받는 앞 프레임(`before`)이 통째로
채울 때와 같다. 그래서 조각을 이은 것이 통째와 바이트까지 같다(Apple GPU 에서 세 컷, NVIDIA 에서 knight-walk 로
확인). 경계가 그런 칸인지는 조각 시험과 이음 시험이 스스로 단언하고, RIFE 없이 도는
`test_each_piece_of_a_public_cut_after_the_first_starts_at_a_cell_the_filling_starts_again_at` 가 모든 판에서 본다.
누가 경계를 옮기면 그 시험들이 실패한다. pip-jump 는 칸 10 과 62 사이에 그런 칸이 없어 가운데 조각이 크다.

이음 시험은 조각이 하나라도 이번 판에 남지 않았거나 다른 판의 표식이면 실패한다. 레인에서는 조각 셋이 모두 끝난
뒤에 이음 시험을 혼자 돌린다. `verdict` 는 이음 시험이 토막 안에서 돌았거나, 이은 조각이 혼자 돌지 않았거나, 그
조각이 끝나기 전에 시작했으면 실패한다.

| 시험 | 칸 | 까닭 | 한도 |
|---|---|---|---|
| 조각 `[knight-walk-1of3]` `[knight-walk-2of3]` `[knight-walk-3of3]` | 0–19, 20–39, 40–64 | 통째는 649.2초(호출 464번)로 예산을 넘었다 | 각 540초 |
| 조각 `[pip-run-1of3]` `[pip-run-2of3]` `[pip-run-3of3]` | 0–19, 20–39, 40–64 | 통째는 799.6초(호출 548번)로 예산을 넘었다 | 각 540초 |
| 조각 `[pip-jump-1of3]` `[pip-jump-2of3]` `[pip-jump-3of3]` | 0–9, 10–61, 62–71 | 통째는 521.0초(호출 450번), 예산까지 19초 | 각 540초 |
| 이음 `[knight-walk]` `[pip-run]` `[pip-jump]` | 전부 | 조각 셋이 끝난 뒤에 돈다 | 540초 |
| `test_the_default_model_s_frame_dragged_off_still_feet_is_caught_wherever_rife_v4_6_s_was[knight-walk-ncnn]` | | 혼자 171초, 토막 안에서 195초. 그 토막이 예산을 넘었다 | 540초 |
| `test_the_default_model_s_frame_dragged_off_still_feet_is_caught_wherever_rife_v4_6_s_was[pip-jump-ncnn]` | | 혼자 188초 | 540초 |

공개 컷 통째가 예산을 넘는 것은 바이너리를 부를 때마다 약 1.2초가 준비에 들고(프레임 크기와 무관, 프로세스의 시작은
0.02초) 컷 하나가 수백 번 부르기 때문이다. 그 준비를 컷마다 한 번으로 줄이는 것(바이너리를 한 번만 띄우기)은 아직
정하지 않은 일이다. 한도는 그 시간을 끝까지 재기 위한 것이고, 넘으면 실패다.

엔진은 이 실행이 깐 것만 찾는다: 밖에서 온 `SPRITE_GEN_*` 와 `CUDA_LANE_*` 가 없고(실행이 정하는 바이너리, 모델, 장치뿐), 사용자
데이터 디렉터리(윈도우는 `LOCALAPPDATA`, 그 밖은 `XDG_DATA_HOME`)가 비어 있고(토막마다 새로), PATH 에 rife-ncnn-vulkan 이 없다.
임시 디렉터리, pip 캐시, CUDA 캐시도 그 디렉터리 안을 가리키므로 실행은 디렉터리 밖에 아무것도 쓰지 않고,
디렉터리를 통째로 지우면 실행이 쓴 것이 모두 지워진다.

`run.json` 은 커밋, GPU 와 드라이버, `pip freeze`, 어느 시험을 돌았는지(`gates`, `real_rife or torch_rife or rife_pinned`)와
토막마다의 시간을 적는다. GPU 레인이 통과했다는 것은 그 커밋에서 `verdict` 가 `run.json` 을 썼다는 뜻이고, 그
`run.json` 을 `scripts/release_publish.py --gpu-lane` 에 준다(아래 "Gates 칸"). 두 레인이 같은 Python 을 까는지와, GPU 레인의
PyTorch 가 `pyproject.toml` 이 적은 하한인지도 `tests/release/test_cuda_lane.py` 가 본다.

## 무엇이 바뀌면 GPU 레인이 도나 — 표 하나

`scripts/release_gates.py` 의 `GPU_LANE` 이 그 표다. RIFE 를 돌리거나 RIFE 에게 프레임을 묻는 패키지 모듈마다
(`rife`, `rife_torch`, `rife_install` 을 import 하는 모듈), 그 세 모듈이 맨 위에서 import 하는 패키지 모듈마다
(`sprite_gen/video/frames.py` 처럼 RIFE 가 쓰는 것 — `tests/release/test_release_gates.py` 가 두 목록을 그것에 맞춘다),
RIFE 의 시험이 자기 파일 밖에서 읽는 것(`tests/conftest.py`, `tests/picture_digest.py`,
`tests/video/*_inputs.py`, `tests/fixtures/rife-*`), 레인이 깔고 돌리는 것(`pyproject.toml`, `scripts/cuda_lane.py`,
`scripts/release_gates.py`)이 이름 올라 있다. 시험 파일은 그 표시로 닿는다: 바뀐 시험 파일이 바뀌기 전이나 뒤에
`real_rife`·`torch_rife`·`rife_pinned` 표시를 가졌으면 닿은 것이다(표시를 떼는 변경도 닿는다).

```bash
.venv/bin/python scripts/release_gates.py --since <이전 릴리즈 태그, 또는 GPU 레인이 마지막으로 통과한 커밋> [--to <커밋>]
```

은 닿은 파일을 이름 댄다. 닿은 것이 없으면 그 릴리즈에서 GPU 레인을 돌지 않아도 되고, 페이지에는 돌지 않았다고
적힌다.

## 통과는 트리 하나의 것이다

릴리즈가 문을 통과했다는 것은 태그의 트리에서 리눅스 레인이 통과했고(위 정의), GPU 레인이 그 트리에서
통과했거나 돌지 않은 까닭이 페이지에 적힌다는 뜻이다(아래 "Gates 칸"). 레인은 커밋의 트리를 잰다: PR 머리와 그것을
머지한 커밋의 트리가 같으면(PR 이 최신 main 위에 있었으면) PR 머리에서 돈 실행이 머지 커밋의 영수증이다 — 같은
것을 두 번 재지 않는다. 트리가 다르면 다른 것을 잰 것이므로 머지 커밋에서 다시 돈다. 이전 릴리즈나 부모 커밋의
통과를 다른 트리로 옮겨 적지 않는다. 패키지도 그 트리의 것이다: `SOURCE_SHA` 의 트리가 태그의 트리가 아닌
디렉터리는 그 릴리즈에 쓰지 못한다(아래 5).


## 한 묶음

1. **릴리즈 커밋** — `CHANGELOG.md` 의 `## Unreleased (vX.Y.Z)` 절을 `## vX.Y.Z - <제목>` 으로
   바꾸고, `pyproject.toml` 의 `version` 과 `SKILL.md` 의 `version:` 을 그 버전으로 맞춘다
   (둘의 일치는 `tests/packaging/test_version_ssot.py` 가 강제한다).
2. **PR 로 `main` 머지** — `main` 은 보호 브랜치라 직접 push 가 거부된다. PR 을 최신 `main` 위에 올리고(그래야
   머지 커밋의 트리가 PR 머리의 것과 같다), PR 머리의 SHA 로 리눅스 레인 워크플로를 한 번(`suite` 잡 여섯)
   `-f artifact=true` 와 함께 돌린다. 이 실행의 패키지가 태그의 패키지가 된다(아래 4).

   ```bash
   gh workflow run linux-lane.yml --repo aldegad/sprite-gen-lane -f sha=<PR 머리 SHA> -f ref=<브랜치나 PR> -f artifact=true
   .venv/bin/python scripts/release_gates.py --since <이전 릴리즈 태그> --to <PR 머리 SHA>
   ```

   `release_gates.py` 가 GPU 레인에 닿은 파일을 대면, 그 SHA 로 `pack` 한 `scripts/cuda_lane.py` 를 GPU 호스트에서
   `prepare`, 토막마다 `test`, `verdict` 로 돌리고 `run.json` 을 받아 둔다(위 "GPU 레인"). 닿은 것이 없으면 돌지 않는다.
3. **태그 push** — 코드네임 접두사 없는 `vX.Y.Z` 로, 머지 커밋에.

   ```bash
   git tag vX.Y.Z && git push origin vX.Y.Z
   ```

4. **패키지를 받는다** — 2 의 실행에서. `package` 잡은 같은 실행의 여섯 몫이 모두 통과한 뒤에만 돌고,
   `scripts/linux_lane.sh --package` 가 손대지 않은 두 번째 클론에서 wheel·sdist 를 빌드해 `SHA256SUMS`·
   `SOURCE_SHA`(잰 커밋) 와 함께 네 파일을 쓴다. 워크플로는 그 넷만 `package-<SHA>` 산출물로 14일 동안 남긴다.

   ```bash
   gh run download <실행 id> --repo aldegad/sprite-gen-lane -n package-<PR 머리 SHA> -D <빈 디렉터리>
   ```

   태그 커밋의 트리가 PR 머리의 것과 다르면(머지하는 동안 `main` 이 움직였으면) 2 의 실행은 태그를 잰 것이 아니다:
   태그 SHA 로 워크플로를 `-f artifact=true` 와 함께 다시 돌려 그 패키지를 받는다.
5. **페이지를 낸다** — 태그가 있는 체크아웃에서.

   ```bash
   .venv/bin/python scripts/release_publish.py --tag vX.Y.Z --prebuilt <받은 디렉터리> \
       [--gpu-lane <run.json> | --gpu-unmeasured "<돌지 않은 까닭>"]
   ```

   `SOURCE_SHA` 의 트리가 태그의 트리이고 `SHA256SUMS` 가 두 아카이브와 맞을 때만 붙인다. 그 버전의
   CHANGELOG 절을 본문으로, 그 뒤에 Gates 칸을 붙이고(아래), 절이 이름 댄 GIF 를 자산으로 함께 붙여 릴리즈를
   생성한다.
6. **확인은 `gh release view`** — 태그를 push 한 것으로 끝이 아니다. 이게 성공해야 릴리즈가 끝난 것이다.

   ```bash
   gh release view vX.Y.Z --repo aldegad/sprite-gen
   ```

## 핫픽스 — 옛 릴리즈 위의 패치 버전

앱처럼 옛 릴리즈를 물고 있는 쪽에 수정 하나만 보내야 할 때는, main 에 쌓인 미출시 변경을 싣지 않고 그 릴리즈의
태그 위에 수정 커밋만 얹어 패치 버전을 낸다. 위 "한 묶음" 과 다른 점은 셋이다.

1. **가지는 옛 태그에서 딴다** — `git switch -c hotfix/vX.Y.Z vX.Y.W`. 수정 커밋을 cherry-pick 하고, 그 트리의
   "한 묶음" 1 처럼 릴리즈 커밋을 만든다(CHANGELOG 의 `## vX.Y.Z - <제목>` 절, `pyproject.toml`, `SKILL.md`). 충돌을 푼
   것이 수정의 뜻을 바꾸면 멈춘다.
2. **main 에 머지하지 않는다** — 가지를 push 하고, 그 가지 머리 SHA 에서 **그 트리의** `docs/release.md` 가 정한 레인을
   돈다. 옛 트리의 문서와 스크립트가 그 릴리즈의 절차다(레인 스크립트도 그 트리의 것이 돈다). `--shard` 를 모르는 옛
   트리(4.3 줄처럼 `linux_lane.sh` 가 `--rife-unmeasured`·`--rife-only` 로 나뉘는 것)는 레인 레포의 가지 `rife-split`
   에 남긴 옛 워크플로로 돈다: `gh workflow run linux-lane.yml --repo aldegad/sprite-gen-lane --ref rife-split -f sha=<가지
   머리 SHA> -f ref=<가지> -f artifact=true`. 그 실행은 `--rife-unmeasured`(exit 3)와 `--rife-only`(exit 0) 두 잡이
   함께 초록이면 통과다. 태그는 레인이 잰 바로 그 커밋에 붙인다. 통과는 트리 하나의 것이므로 머지 커밋이 없어도 같은 규칙이다. 패키지와 페이지는 "한 묶음" 4–6 과
   같다.
3. **Latest 를 되돌린다** — `gh release create` 는 새 릴리즈를 Latest 로 만든다. 더 높은 버전이 이미 공개돼 있으면
   페이지를 낸 바로 뒤 그 버전으로 되돌리고 확인한다.

   ```bash
   gh release edit <가장 높은 태그> --latest --repo aldegad/sprite-gen
   gh release list --repo aldegad/sprite-gen --limit 3
   ```

같은 수정은 main 에도 PR 로 넣는다. main 의 CHANGELOG 에는 `## vX.Y.Z` 절을 버전 순서 자리에 두어, 다음 정식
릴리즈가 그 수정을 빠뜨리지 않고 핫픽스의 기록도 남게 한다. v4.3.1 이 이 길로 나갔다(4.3.0 위에, 4.4.0 이 이미
공개된 뒤).

## Gates 칸 — 무엇이 돌았고 무엇이 돌지 않았나

`release_publish.py` 는 CHANGELOG 절 뒤에 `### Gates` 칸을 붙인다(`scripts/release_gates.py` 의 `record()`). 문마다
한 줄이다.

- 리눅스 레인: `--prebuilt` 로 붙인 패키지를 만든 실행이 잰 커밋과, 그 트리가 태그의 트리라는 것. `--prebuilt`
  없이 그 자리에서 빌드했으면 리눅스 레인의 패키지를 붙이지 않았다는 것.
- GPU 레인: 넷 중 하나.
  - `--gpu-lane <run.json>` 의 실행이 태그의 트리에서 통과했다 — 통과한 커밋과 GPU. 그 실행이 시험을 이름으로
    남겼으면 몇 개 가운데 몇 개를 돌았는지와, 남긴 시험을 `--gpu-unmeasured` 의 까닭과 함께 NOT RUN 으로 적는다.
    예산을 넘겨 혼자 돈 시험이 있으면 예산 안에서 돈 수와 넘겨 혼자 돈 수를 따로 적고, 넘긴 시험마다 돈 것으로 잰
    시간과 바이너리 호출 수를 `--gpu-over-budget` 의 까닭과 함께 적는다. 어느 쪽이든 까닭이 없으면 스크립트가 멈춘다.
  - 돌지 않았고, 이전 릴리즈 뒤로(`--gpu-lane` 이 태그와 다른 트리의 통과면 그 통과 뒤로) GPU 레인에 닿는 파일이
    바뀌지 않았다 — "did not run" 과 무엇에서부터 쟀는지.
  - 닿는 파일이 바뀌었는데 돌지 않았다 — `--gpu-unmeasured` 로 준 까닭이 그대로, 닿은 파일과 함께 적힌다
    ("NOT RUN (<까닭>)").
  - 닿는 파일이 바뀌었는데 통과한 `run.json` 도 까닭도 없다 — 스크립트가 멈추고 페이지를 내지 않는다.

`run.json` 이 통과가 아니거나, RIFE 의 시험 일부만 돌았으면(`gates` 가 `real_rife or torch_rife or rife_pinned` 가 아니면) 통과로
읽지 않고 멈춘다. 조용히 건너뛴 문은 없다: 돌지 않은 문은 돌지 않았다고, 왜인지와 함께 페이지에 남는다. 이 판정은
`tests/release/test_release_publish.py` 가 본다.

## 이미 있는 릴리즈는 건드리지 않는다

이미 페이지가 있는 태그로 스크립트를 다시 돌리면 **아무것도 만들지 않고 아무것도 고치지 않고**
통과한다(`… already has a release page …; body and assets left untouched.`). 실패한 실행을 다시
돌려도 공개된 페이지를 덮어쓰지 않는다는 뜻이고, 반대로 **이미 공개된 페이지의 본문·자산을 이
스크립트로 고칠 수는 없다** — 고칠 일이 생기면 `gh release edit` / `gh release upload` 로 직접 한다.

## 쇼케이스 GIF 는 레포에 커밋된 것만 붙는다

스크립트가 자산으로 첨부하는 GIF 는 **두 조건을 모두 만족한 것뿐**이다:

- 그 버전의 CHANGELOG 절이 `docs/assets/<이름>.gif` 로 이름을 댄다 (본문의 맨 `<이름>.gif` 도
  `docs/assets/` 안에 그 파일이 있으면 같은 것으로 본다), **그리고**
- 그 파일이 레포에 커밋돼 있다.

즉 **레포 밖에서 만든 GIF 는 게이트가 붙이지 못한다.** v2.5.4 처럼 쇼케이스 클립을 레포에 커밋하지
않고 릴리즈 자산으로만 올리는 경우, 그 GIF 는 릴리즈가 생성된 뒤 손으로 올린다:

```bash
gh release upload vX.Y.Z <clip>.gif --repo aldegad/sprite-gen
```

본문에서 그 클립을 보여주려면 릴리즈 다운로드 URL
(`https://github.com/aldegad/sprite-gen/releases/download/vX.Y.Z/<clip>.gif`)로 임베드하고,
공개 후 그 URL 이 200 인지 확인한다. 반대로 CHANGELOG 절이 `docs/assets/…` 경로를 이름 댔는데 그
파일이 체크아웃에 없으면, 죽은 이미지가 달린 페이지를 내보내는 대신 **스크립트가 멈춘다.**

## 태그 없이 미리 돌려보기

`--dry-run` 으로 같은 판정을 돌린다. 태그도, 릴리즈도, 업로드도 없이 제목·본문·첨부 목록만 찍는다.
`--checkout` 의 `CHANGELOG.md` 를 읽으므로, 릴리즈 커밋을 준비하는 브랜치에서 본문을 미리 읽어 볼 수
있다. `--prebuilt` 없이 돌리면 그 자리에서 빌드하므로, 빌드하지 않는 기계에서는 `--skip-build`(GIF
만 붙는 목록)로 판정만 본다.

## 스크립트가 멈추는 경우

전부 "조용히 이상한 페이지" 대신 실패를 고른 지점이다.

- 태그에 해당하는 `## vX.Y.Z` 절이 `CHANGELOG.md` 에 없다 (있는 절 목록을 같이 찍는다).
- 그 절이 비어 있다.
- 절이 이름 댄 `docs/assets/…gif` 가 체크아웃에 없다.
- `--prebuilt` 디렉터리가 wheel 하나·sdist 하나·`SHA256SUMS`·`SOURCE_SHA` 말고 다른 것을 담고
  있거나, 아카이브 버전이 태그와 다르거나, `SOURCE_SHA` 의 트리가 태그의 트리가 아니거나, `SHA256SUMS` 가
  아카이브와 맞지 않는다 — 다른 커밋의 빌드나 낡은 아카이브가 이번 릴리즈 자산으로 섞이는 것을 막는다.
- 그 자리에서 빌드할 때 빌드 디렉터리가 비어 있지 않다 — 같은 이유다.
- GPU 레인에 닿는 파일이 바뀌었는데 통과한 `--gpu-lane` 도 `--gpu-unmeasured` 의 까닭도 없다, 또는
  `--gpu-lane` 의 `run.json` 이 통과가 아니거나 RIFE 의 시험 일부만 돌았다(위 "Gates 칸").
- `gh` 가 "릴리즈가 있다/없다" 를 답하지 못했다 (토큰 없음, 네트워크 끊김, 5xx). **모르는 답은
  '없음' 으로 읽지 않는다** — 그대로 멈춘다.

## `release not found` 는 "레포 없음" 이기도 하다

`gh release view` 는 **없는 레포·권한 없는 레포**에 대고 물어도 똑같이 `release not found` 로 답한다.
"릴리즈가 아직 없다" 와 "레포 이름을 잘못 썼다" 가 같은 문장인 셈이다. 스크립트의 기본 `--repo` 는
`aldegad/sprite-gen` 이라 보통은 이 모호함에 도달하지 않고, 도달하더라도 뒤따르는 생성이 크게
실패한다. `--repo` 를 손으로 줄 때만 주의하면 된다 — 오타가 "아직 릴리즈가 없네" 로 읽힌다. `gh` 의
입자도 한계이지 스크립트가 고칠 수 있는 것이 아니다.

## Related

- [docs/README.md](README.md) — documentation index
- `scripts/linux_lane.sh` — every test but RIFE's, in shares, and the release build, run per commit by
  [aldegad/sprite-gen-lane](https://github.com/aldegad/sprite-gen-lane)'s workflow on GitHub-hosted runners
- `scripts/cuda_lane.py` — the GPU lane: RIFE's tests (the binary on Vulkan, the torch backend on CUDA), on the
  maintainer's NVIDIA host
- `scripts/release_gates.py` — which files reach the GPU lane, and the gates block of the release page
