<h1 align="center">
  <img src="docs/assets/siteguard-logo.svg" alt="SiteGuard" width="500">
</h1>

SiteGuard는 공사 현장 자재 구역의 사람과 개를 감지하고, 접근 구역과 체류 시간을 바탕으로 LED와 음향을 제어하는 오프라인 우선 Edge AI 엔진입니다. 카메라, 영상 파일, Mock 입력은 같은 추적·ROI·상태머신을 사용합니다. 현장 이벤트는 SQLite에 저장됩니다.

## 작업 내역

### 2026-11-20 (KST) — SiteGuard 초기 구현

- 카메라·영상 파일·Mock 입력을 연결하고, 사람·개 검출과 객체 추적, 3단계 ROI, 체류 시간에 따른 경고·해제 로직을 구현했습니다.
- Arduino Nano 33 BLE 펌웨어와 USB Serial 제어를 추가했습니다. 통신이 끊기면 LED와 음향 출력을 해제합니다.
- 웹 대시보드에서 영상·이벤트 조회와 ROI 편집을 지원합니다. 이벤트와 영상 클립을 로컬에 저장하며, 네트워크 복구 후 전송 대기 이벤트를 재시도합니다.
- Jetson Nano 4GB 설치·실행 스크립트와 모델 준비 절차를 추가했습니다. Jetson 기본 모델은 SSD-MobileNet-v2이고, PC 영상 검증에는 YOLO11n을 사용했습니다.
- PC 자동 테스트 35개, 실제 개 영상 90프레임 처리, Arduino 펌웨어 컴파일, Mock 수신기 재전송을 확인했습니다. Jetson 실기기 추론과 실제 장치 연결, WISE-PaaS 테넌트 연동은 현장 검증이 남았습니다. [검증 보고서](docs/TEST_REPORT.md) · [구현 PR #1](https://github.com/KiHyeonLee1121/Site_Guard/pull/1)

## PC에서 바로 실행

~~~bash
git clone https://github.com/KiHyeonLee1121/Site_Guard.git
cd Site_Guard
./scripts/run_mock.sh --benchmark
python3 -m unittest discover -s tests -v
./scripts/test_firmware_host.sh
~~~

Mock은 Python 표준 라이브러리만 사용합니다. 기본 시나리오는 ROI 1 통과, 사람과 개의 ROI 2 체류, ROI 3 직접 진입, 경고 해제를 실행합니다. 화면에서 보려면 다음 명령을 실행하고 [대시보드](http://127.0.0.1:8765)를 엽니다.

~~~bash
./scripts/run_mock.sh --config config/demo.yaml --realtime --stay-open
~~~

## PC에서 실제 개 영상 검출

Linux x86-64와 Python 3.10–3.12에서 CPU 추론을 실행합니다.

~~~bash
python3 -m venv .venv-pc
.venv-pc/bin/python -m pip install --index-url https://download.pytorch.org/whl/cpu torch==2.6.0 torchvision==0.21.0
.venv-pc/bin/python -m pip install -r deployment/development/requirements-yolo.txt
./scripts/setup_model.sh yolo
SITEGUARD_PYTHON=.venv-pc/bin/python ./scripts/run_video.sh /path/to/dog.mp4 \
  --detector yolo --dry-run --dashboard --realtime --stay-open
~~~

대시보드의 ROI 편집기에서 기본 예시를 실제 영상과 카메라 설치 위치에 맞춰 보정합니다.

## Jetson Nano 4GB에서 실행

최초 설치와 모델 준비에 네트워크가 필요합니다. 준비된 장비에서 판단·경고·SQLite 기록은 인터넷 없이 동작합니다.

~~~bash
./scripts/check_jetson_env.sh
./scripts/bootstrap_jetson.sh --install
./scripts/install_jetson_inference.sh
./scripts/setup_model.sh jetson
SITEGUARD_PYTHON=.venv-jetson/bin/python ./scripts/run_mock.sh --benchmark
./scripts/run_camera.sh --camera-index 0 --dry-run
~~~

카메라와 ROI 확인, 펌웨어 업로드를 마친 뒤 Serial을 연결합니다.

~~~bash
./scripts/run_camera.sh --camera-index 0 --serial-port /dev/ttyACM0 --record
~~~

기본 Jetson 백엔드는 COCO SSD-MobileNet-v2와 JetPack 시스템 TensorRT를 사용합니다. YOLO11n ONNX의 Jetson TensorRT FP16 빌드는 대상 장비에서 검증합니다. 설치, 측정, 확인 항목은 [Jetson 설치](docs/JETSON_SETUP.md), [호환성](docs/JETSON_COMPATIBILITY.md), [검증 보고서](docs/TEST_REPORT.md)에 있습니다.

## 작업 문서

### Jetson의 SiteGuard 관제 화면

서비스는 `config/edge-server.yaml`을 읽고 Jetson의 `127.0.0.1:8080`에서 대기합니다. 노트북에서 터널을 연 다음 [관제 화면](http://127.0.0.1:8080/)에 접속합니다.

~~~powershell
ssh -N -o AddressFamily=any -L 127.0.0.1:8080:127.0.0.1:8080 siteguard-jetson
~~~

기본 프로필은 COCO 사전학습 YOLO11n을 입력 크기 320의 ONNX로 실행합니다. TensorRT 엔진과 호환 바인딩을 갖춘 장치에서는 프로필의 `backend`, `device`, `model`, `metadata`를 GPU용 값으로 설정합니다. `vision.start_enabled`로 부팅 시 추론 시작 여부를 설정합니다. AI를 끄면 추적·체류 상태와 경고 출력이 초기화되고 이벤트 DB가 유지됩니다. 실기기 카메라는 PIR 감지 시 켜지며 10초 연속 미감지 시 캡처를 닫습니다. AI를 꺼도 PIR 기반 미리보기는 가능합니다. [PIR 절전·이벤트 구분](docs/PIR_CAMERA.md)을 참고하세요.

운영 프로필은 `firmware/siteguard_controller/siteguard_controller.ino`의 Nano 33 BLE 컨트롤러 v2에 연결합니다. `serial.port`는 장치의 `/dev/serial/by-id/` 경로와 일치해야 합니다. Arduino를 연결하면 대시보드에서 PIR, LED, 스피커 상태를 확인할 수 있습니다. 현장 ROI를 하나 이상 저장하면 해당 구역의 자동 경고가 작동합니다. AI를 끄거나 ROI를 전부 지우면 경고가 해제됩니다. 정해진 클라우드 게이트웨이가 있을 때 환경 변수와 `cloud.enabled`를 설정합니다.

영상 아래의 ROI 1·2·3 중 하나를 선택하고 **폴리곤 그리기**를 누릅니다. 영상에서 꼭짓점을 3~64개 찍고, 첫 꼭짓점이나 **모양 닫기**를 누릅니다. 닫은 뒤에도 꼭짓점을 드래그해 경계를 조정할 수 있습니다. **저장**하면 Jetson의 ROI 파일에 기록되고 다음 추론 프레임부터 적용됩니다.

`deployment/jetson/siteguard.service`의 사용자와 프로젝트 경로를 설치 장치에 맞춰 적용합니다. 서비스 상태와 로그는 Jetson에서 `systemctl status siteguard.service`, `journalctl -u siteguard.service -n 40`으로 확인합니다.

| 작업 | 문서 |
| --- | --- |
| 전체 시스템과 팀 인터페이스 | [아키텍처](docs/ARCHITECTURE.md) · [모듈 계약](docs/MODULE_INTERFACES.md) · [팀 개발](docs/TEAM_DEVELOPMENT.md) |
| 카메라 보정과 장치 연결 | [ROI 정책](docs/ROI_POLICY.md) · [하드웨어](docs/HARDWARE_CONNECTION.md) · [Serial](docs/SERIAL_PROTOCOL.md) |
| 관리자 화면과 Wi-Fi | [대시보드](docs/DASHBOARD.md) |
| 강의실 시연 | [시연 가이드](docs/DEMO_GUIDE.md) |
| 모델 출처 및 다운로드 | [모델 관리](models/README.md) |
| 오프라인 큐와 WISE-PaaS | [클라우드 연결](docs/CLOUD.md) |

기본 설정은 `config/default.yaml`에 있으며 JSON 호환 YAML입니다. 모든 실행 옵션은 `python3 -m siteguard --help`로 확인합니다. 소스코드 라이선스는 [MIT](LICENSE)이며 외부 모델과 라이브러리에는 각 제공자의 조건이 적용됩니다.
