# Wi-Fi 대시보드와 이벤트 수신

Jetson과 노트북을 같은 Wi-Fi에 연결합니다. 영상·ROI·경고 판단·Arduino 출력은 Jetson에서 실행하며, 노트북은 대시보드를 보고 이벤트 사본을 저장합니다.

## 노트북 연결

Python 3와 OpenSSH가 필요합니다. `tools/event_receiver.py`, `tools/wireless_client.py`를 같은 폴더에 두고 개인 연결 설정 파일을 준비합니다. 이 노트북에 등록한 SSH 키와 Jetson의 검증된 호스트 키를 사용합니다. 개인 설정 파일과 SSH 개인 키는 Git에 올리지 않습니다.

```json
{
  "jetson_wifi_ip": "JETSON_WIFI_IP",
  "ssh_alias": "siteguard-jetson",
  "receiver_token": "GENERATED_PRIVATE_TOKEN_AT_LEAST_24_CHARACTERS"
}
```

```powershell
python wireless_client.py --config connection.private.json
```

접속 화면은 <http://127.0.0.1:8081/>입니다. 이 주소는 노트북에서 열며, 실제 서버는 Jetson입니다. 클라이언트는 USB 주소 `192.168.55.*`로 연결하지 않습니다. Wi-Fi 주소가 바뀌면 개인 설정의 `jetson_wifi_ip`를 갱신합니다.

같은 암호화된 SSH 연결로 두 방향을 전달합니다.

- 노트북의 8081 → Jetson의 8080: 대시보드, 영상, 이벤트 조회
- Jetson의 8770 → 노트북의 8770: 새 이벤트 자동 수신

클라이언트 창이 열려 있는 동안 연결을 유지하며, 일시적으로 끊기면 다시 연결합니다. 대시보드 HTTP 서버와 이벤트 수신 서버는 각각 내부 주소에서만 대기합니다.

## 이벤트 보관과 재전송

Jetson 운영 설정에서 `cloud.enabled=true`, `cloud.url=http://127.0.0.1:8770/events`를 사용합니다. `.env`의 `SITEGUARD_CLOUD_TOKEN`과 노트북 설정의 `receiver_token`을 일치시킵니다. 이 HTTP 구간은 SSH 터널 내부에서만 사용합니다.

노트북에는 `received-events/received-events.sqlite3`와 읽기 쉬운 `received-events/received-events.jsonl`이 생성됩니다. 수신 시각은 노트북 UTC, 원래 이벤트 시각은 이벤트 본문에 보존됩니다. 같은 이벤트 ID는 한 번만 저장합니다. 재시작하면 SQLite를 기준으로 JSONL을 복구합니다.

클라이언트가 연결되면 기존 이벤트 전체를 읽기 전용으로 가져옵니다. 노트북이나 Wi-Fi 연결이 끊기면 Jetson은 새 이벤트를 SQLite 큐에 남기고 다시 전송합니다. 수신 성공 후 전송 완료로 표시합니다. 이전에 생성된 `cloud_status=disabled` 이벤트는 자동 전송 큐에 넣는 대신 처음 연결할 때 이력으로 가져옵니다. 영상 파일 자동 전송은 포함하지 않습니다.

대시보드의 이벤트 전송 상태 `online`은 수신기가 마지막 이벤트를 수락했다는 뜻입니다. 연결이 없는 동안에는 전송 대기 수가 증가하고, 연결 복구 후 줄어드는지 확인합니다. WISE-PaaS나 외부 클라우드 계정은 사용하지 않습니다.

## 동글 드라이버

현재 TP-Link USB ID `2357:0115`에는 RTL88x2BU 드라이버를 사용합니다. 드라이버 소스는 [RinCat/RTL88x2BU-Linux-Driver](https://github.com/RinCat/RTL88x2BU-Linux-Driver)이며 설치에 사용한 소스와 빌드 기록은 Jetson의 `/home/kihyeon/.siteguard-wireless-setup`에 보관합니다. 커널을 바꾸면 해당 커널에 맞춰 다시 빌드해야 합니다.
