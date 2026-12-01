# 영상 VOD — hosub 에 올리고 링크로 공유하기

영상을 대시보드에 올리면 자동으로 스트리밍용(HLS)으로 변환되고, 계정 없이
링크만으로 볼 수 있는 시청 페이지가 생긴다. 시청자 10명 안팎을 전제로 한다.

```
대시보드 "영상" 페이지 ──업로드──▶ /data/vod/inbox/
                                      │  hosub-vod.service (낮은 우선순위)
                                      ▼  ffmpeg → HLS 1080p + 720p, 썸네일
                               /data/vod/public/<키>/
                                      │  Caddy handle_path /v/*  (정적, 로그인 없음)
                                      ▼
            https://hosub.duckdns.org/v/<키>/   ← 이 링크를 공유
```

- **키**: 영상마다 96비트 무작위 값. 폴더 목록은 나가지 않으므로 링크를 받은 사람만
  볼 수 있다. 검색엔진 차단(`noindex`). 링크가 퍼졌으면 삭제 후 다시 올리면 새 키가 된다.
- **화질**: 원본 짧은 변 기준으로 1080p(최대 5Mbps) + 720p(최대 2.8Mbps). 키우지 않는다.
  재생 중 회선 상태에 따라 자동 전환(hls.js). iPhone/iPad Safari 는 내장 HLS 로 재생.
- **변환 시간**: i7-6700 CPU 인코딩 기준 영상 길이의 절반~2/3 정도. 한 번에 하나씩 처리한다.
- **원본은 한 벌만**: 서버에는 재생용(HLS)만 남긴다. 원본은 외장하드에 하나만 둔다(아래 「원본」).
- **자막**: 화면에 새기지 않고 **자막 트랙**으로 붙인다 — 한국어 기본 켜짐, 끄기·언어 선택 가능(아래 「자막」).

## 설치 (서버, 1회)

`main` 에 머지돼 `/opt/hosub-mcp` 가 최신이 된 뒤:

```bash
# 1. 저장소 디렉터리 (워커·대시보드 모두 hosub 유저로 쓴다)
sudo install -d -o hosub -g hosub /data/vod

# 2. 변환 워커
sudo cp /opt/hosub-mcp/deploy/hosub-vod.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now hosub-vod

# 3. Caddy — deploy/Caddyfile 의 "handle_path /v/*" 블록을 /etc/caddy/Caddyfile 의
#    같은 위치(@dash 앞)에 넣는다. 파일 전체를 덮어쓰지 말 것(서버에만 있는 블록이 있을 수 있음).
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo systemctl reload caddy
```

대시보드(`hosub-dash`)는 업데이트 타이머가 `src/` 변경을 보고 재시작하므로 따로 할 것이 없다.

## 쓰기

- **올리기**: 대시보드 → 영상 → 파일 선택(여러 개 가능). 업로드 중에는 페이지를 닫지 말 것.
  큰 파일(수 GB)을 느린 회선에서 올리면 끊길 수 있다 — 그때는 Tailscale 로 직접 넣는다:
  `scp 영상.mp4 choho@100.106.185.117:/data/vod/inbox/` (복사가 끝나고 30초 뒤 변환 시작)
- **공유**: 목록의 "링크 복사".
- **제목 변경 / 삭제**: 목록의 버튼. 삭제하면 링크가 즉시 404 가 되고 원본도 지워진다.
- **대화로**: `python -m src.vod list` 를 `run_command` 로, 로그는 `read_service_logs("vod")`.

## 자막

트랙(WebVTT)으로 붙인다. 재인코딩이 없어 이미 게시된 영상에도 몇 초면 붙는다.
아이폰 기본 플레이어와 hls.js(안드로이드·PC) 모두 마스터 재생목록의 자막 렌디션을 읽는다.

- **같이 올리기**: 영상과 이름이 같은 자막(`제목.smi`, `제목.srt`, 언어가 여럿이면 `제목.en.srt`)을
  함께 올리면 변환할 때 붙는다. mkv 등 **영상 안의 텍스트 자막**도 자동으로 꺼낸다(그림 자막 PGS 는 불가).
- **나중에 붙이기**: 대시보드 재생 목록의 「자막 추가」, 또는 `python -m src.vod subs <키> <자막파일> [언어]`.
- **SMI**: 한 파일에 섞인 한국어(KRCC)·영어(ENCC)를 언어별 트랙으로 나눈다. CP949 도 읽는다.
  (ffmpeg 의 SAMI 읽기는 클래스를 구분하지 못해 두 언어를 한 화면에 섞으므로 직접 파싱한다)

## 원본 — 서버에 두 벌 두지 않는다

변환이 끝나면 워커가 원본을 처리한다(`settle_original`):

| 영상이 온 곳 | 원본 처리 |
|---|---|
| 외장하드에서 가져옴(`import`) | 하드에 이미 있으므로 서버 사본을 지운다(`meta.source_path`) |
| 대시보드·폰·scp | 보관소 `HOSUB_VOD_ARCHIVE`(=`/mnt/hdd/10_재생목록 원본`)로 `제목.확장자` 로 옮긴다(`meta.archived_path`) |
| 보관소를 못 씀(하드 빠짐 등) | `/data/vod/originals/` 에 둔다 |

외장하드는 choho 전용 마운트(umask 077)라 워커는 `sudo -n` 으로 쓴다. 하드 정리 규칙은
`/mnt/hdd/00_HDD정리_작업지시서.md`(번호 폴더·제목만 이름·자막은 같은 이름)를 따른다.
삭제(`delete`)는 서버의 재생용·메타만 지우고 **하드의 원본은 건드리지 않는다.**

## 외장하드(/mnt/hdd)에 있는 영상을 올릴 때

하드 원본은 그대로 두고 사본을 대기열에 넣는다. 같은 이름의 자막도 함께 가져가고,
변환이 끝나면 서버 사본은 지운다(원본은 하드에 하나만):

```bash
cd /opt/hosub-mcp && sudo HOSUB_VOD_ROOT=/data/vod .venv/bin/python -m src.vod import "/mnt/hdd/<경로>/<영상>.mp4"
```

변환이 끝나면 대시보드 "재생 목록" 페이지에 자동으로 나타난다(목록은 `meta/` 에서 읽는다).

## 저장소를 외장하드로 옮길 때

```bash
sudo systemctl stop hosub-vod
sudo rsync -a /data/vod/ /mnt/<외장하드>/vod/
# .env 에 HOSUB_VOD_ROOT=/mnt/<외장하드>/vod 추가, Caddyfile 의 root 경로도 같이 변경
sudo systemctl restart hosub-dash hosub-vod caddy
```

`inbox/ work/ public/ meta/ originals/` 는 같은 파일시스템에 있어야 한다(게시가 rename 이라).
외장하드는 `fstab` 에 `nofail` 로 넣고, 서비스 유닛의 `RequiresMountsFor=` 도 그 경로로 바꾼다.

## 한계

- **업로드 이어받기 없음** — 끊기면 처음부터. 큰 파일은 위의 scp 경로를 쓴다.
- **HDR 영상**(최근 iPhone 기본 촬영)은 SDR 로 변환할 때 톤매핑을 하지 않아 색이 바래 보일 수 있다.
  필요해지면 변환 필터에 톤매핑을 추가한다.
- **동시 시청자 상한 = 집 업로드 대역폭.** 1080p 최대 5Mbps × 10명 = 50Mbps.
  넘으면 플레이어가 720p 로 내려가고, 그래도 부족하면 버퍼링이 생긴다.
- 하드웨어 인코딩(Quick Sync)은 쓰지 않는다 — `hosub` 가 `render` 그룹이 아니고, 이 GPU 의
  VAAPI 드라이버는 CQP 모드만 지원한다. 10명 규모에서는 CPU 인코딩으로 충분하다.
