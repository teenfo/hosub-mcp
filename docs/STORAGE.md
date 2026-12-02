# 외장 디스크 감시와 복구

서버의 외장 디스크 두 개가 USB 로 붙어 있다.

| 마운트 | 장치 | 쓰는 것 |
|---|---|---|
| `/data` | Samsung T5 EVO SSD (ext4, `UUID=0f628239…`) | 영상 재생·변환(`/data/vod`), LLM 게이트웨이, Roxlogy 앨범, 트레이딩 데이터 |
| `/mnt/hdd` | Seagate Expansion 5TB (NTFS, ntfs-3g) | SMB 공유, 일일 백업, 영상 원본 보관 |

## 감시

`hosub-storage-check.timer` 가 1분마다 `python -m src.storage_health` 를 부른다
(`src/storage_health.py`). 문제가 있으면:

- 대시보드 **모든 페이지 맨 위에 빨간 경고** — 언제부터, 멈춘 기능, 다시 인식된 장치
- 복구되면 24시간 동안 노란 "장애가 있었다" 안내(닫을 수 있음)
- 감시가 5분 넘게 안 돌면 회색 경고
- MCP `get_system_status` 의 `storage` 필드, 저널(`journalctl -u hosub-storage-check`)

판정: `disk_absent`(빠짐) · `not_mounted` · `stale`(사라진 장치를 붙잡음 — 아래 사례) ·
`read_only` · `io_error` · `hung`(5초 무응답).

설치(1회):

```bash
sudo cp /opt/hosub-mcp/deploy/hosub-storage-check.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now hosub-storage-check.timer
```

## 사례 — 2026-12-02 `/data` 끊김

09:18:24 USB 연결이 2초 끊겼다 다시 잡혔다. 커널은 디스크를 `sda` → `sdb` 로 다시 인식했지만
`/data` 는 사라진 `/dev/sda1` 을 붙잡은 채, 쓰던 데이터를 못 써 저널이 중단되고 읽기 전용으로
잠겼다. 영상 링크 400, LLM 게이트웨이 쓰기 실패, 앨범 빌드 실패, `hosub-vod` 는 systemd 가
멈춤(`RequiresMountsFor=/data`). 감시가 없어 10시간 뒤에야 발견했다. USB 절전은 꺼져 있었다
(장치 `power/control=on`) — 케이블·전원 또는 UAS 드라이버 재설정으로 본다.

## 복구 절차 (`stale` / `read_only` 일 때)

한 번에 60초를 넘는 명령은 MCP 가 끊으므로 단계별로 나눠 실행한다.

```bash
# 1. /data 를 쓰는 것 멈추기 (hosub-vod 는 이미 멈춰 있다)
sudo systemctl stop llm-gateway
sudo lsof +f -- /data            # 남은 사용자 확인 (smbd 는 그대로 둬도 된다)

# 2. 끊긴 예전 마운트 해제 — 새 장치(예: sdb1)는 아직 아무 데도 안 붙어 있어야 한다
sudo umount -l /data
lsblk -o NAME,MOUNTPOINTS,MODEL | grep -A1 "T5 EVO"

# 3. 파일시스템 검사 — 쓰기 도중 끊겼으므로 반드시. 오래 걸릴 수 있어 별도 유닛으로
sudo systemd-run --unit=data-fsck -p RemainAfterExit=yes \
  bash -c 'e2fsck -f -p -v /dev/sdb1 > /root/data-fsck.log 2>&1; echo RC=$? >> /root/data-fsck.log'
sudo cat /root/data-fsck.log     # RC=0/1 이면 정상. 4 이상이면 e2fsck -f -y 를 검토

# 4. 다시 마운트(fstab 의 UUID 로) + 쓰기 확인
sudo mount /data && findmnt /data && sudo touch /data/.rw && sudo rm /data/.rw

# 5. 서비스 복귀
sqlite3 /data/llm-gateway/llmgw.db 'PRAGMA integrity_check;'   # ok
sudo systemctl start llm-gateway
sudo systemctl restart hosub-vod smbd
sudo systemctl reset-failed roxlogy-album roxlogy-album-faces
sudo systemctl start roxlogy-album roxlogy-album-faces
sudo systemctl stop data-fsck; sudo systemctl reset-failed data-fsck

# 6. 확인 — 영상 링크 200, 게이트웨이 healthy, 실패 유닛 0, 대시보드 경고가 사라짐
```

`/mnt/hdd`(NTFS)가 끊기면 같은 순서로 하되 검사는 `ntfsfix -n`(읽기 전용 점검)부터 한다.
`hosub-backup`(04:30)·`hosub-data-mirror`(05:10)가 이 하드에 쓰므로 그 시각 전에 복구한다.

## 다시 끊기면

같은 디스크가 또 끊기면 UAS 대신 usb-storage 드라이버로 쓰게 한다(조금 느려지지만 안정적):
커널 인자 `usb-storage.quirks=04e8:6200:u` (T5 EVO 의 VID:PID). 그 전에 본체 뒷면 포트·다른
케이블로 옮겨 본다 — 옮기기 전에 위 1~2단계로 안전하게 떼어 낸다.
