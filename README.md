# 단아와 친구들 · 익명 다이닝 픽 & 최적 루트 웹앱

친구들끼리 만났을 때 눈치 보지 않고 익명으로 가고 싶은 식당·메뉴(최대 3곳)를 픽하면, 다수결 및 실시간 네이버 플레이스/캐치테이블 데이터(영업 여부·방문자 대기 통계·조기마감 주의·거리)를 반영해 포츈쿠키로 최종 식당을 정하고 실제 버스정류장·카카오택시 예상 요금까지 알려주는 웹앱입니다.

---

## 1. 무료 클라우드 배포 가이드 (Render · 카드 등록 없이 무료)

이 폴더에는 `render.yaml`, `Dockerfile`, `Procfile`, `requirements.txt`, `.gitignore`와 Git 저장소가 이미 모두 세팅되어 있습니다.

### 1단계: GitHub에 새 저장소(Repository) 만들기
1. [GitHub 새 저장소 만들기](https://github.com/new) 페이지에 접속합니다.
2. Repository name에 **`dana-friends`** 를 입력하고(Public 또는 Private 선택), 아래 아무 체크박스도 체크하지 않은 상태로 **`Create repository`** 를 누릅니다.
3. 맥북 **`터미널(Terminal)`** 앱을 열고 아래 3줄만 복사해 붙여넣습니다 (`본인깃허브아이디` 부분만 바꾸세요):

```bash
cd /Users/kimdana/Desktop/academy-todo/menu-vote
git remote add origin https://github.com/본인깃허브아이디/dana-friends.git
git push -u origin main
```

### 2단계: Render에서 무료 배포 클릭 (1분 소요)
1. [Render.com](https://render.com/) 에 접속해 **`GitHub으로 로그인`** 합니다.
2. 우측 상단 **`New +`** → **`Blueprint`** (또는 **`Web Service`**) 를 클릭합니다.
3. 방금 올린 **`dana-friends`** 저장소를 연결하고 **`Deploy`** 를 누르면 `render.yaml` 설정을 자동으로 읽어 약 1분 만에 배포가 완료됩니다!
4. 생성된 **`https://dana-and-friends-xxxx.onrender.com`** 주소를 카톡 단톡방에 공유해 두면, **맥북과 안티그래비티를 모두 꺼놓아도 24시간 무료로** 친구들 각자 스마트폰에서 접속해 사용할 수 있습니다.

> **참고**: Render 무료 플랜은 15분 이상 아무도 접속하지 않으면 절전 모드로 들어갔다가, 누군가 링크를 열면 약 20~30초 만에 자동으로 다시 깨어납니다. 모임 직전에 방장이 먼저 링크를 한 번 열어두면 친구들은 대기 없이 즉시 접속됩니다!

---

## 2. 로컬 실행 방법 (내 맥북에서만 띄울 때)

```bash
cd /Users/kimdana/Desktop/academy-todo/menu-vote
python3 server.py
```

브라우저에서 `http://localhost:8765` 로 접속합니다.
