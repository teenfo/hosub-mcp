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
- **원본 보관**: `originals/<키>.<확장자>` — 화질 설정을 바꿔 재변환할 때 쓴다.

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

## 외장하드(/mnt/hdd)에 있는 영상을 올릴 때

`/mnt/hdd` 는 NTFS 이고 `choho` 만 읽을 수 있게(umask=077) 마운트돼 있어 `hosub` 워커가 직접
못 읽는다. 하드의 원본은 건드리지 않고 **사본을 inbox 로 복사**한다(시각 보존 → 30초 대기 없이 바로 대상):

```bash
sudo cp --preserve=timestamps "/mnt/hdd/<경로>/<영상>.mp4" /data/vod/inbox/
sudo chown hosub:hosub "/data/vod/inbox/<영상>.mp4"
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
