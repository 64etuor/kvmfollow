# KVMFollow

Logitech 키보드의 Easy-Switch 버튼을 누르면 마우스도 같은 컴퓨터로 이동합니다. Mac에서 DDC/CI를 지원하는 공유 모니터의 입력을 함께 바꿀 수 있습니다.

[English](README.md) · [설정 예시](examples/) · [MIT 라이선스](LICENSE)

## 설치와 실행

1. 각 컴퓨터에서 키보드와 마우스를 같은 번호에 페어링합니다. 컴퓨터마다 서로 다른 번호를 씁니다.
2. Python 3.9 이상 가상환경에서 저장소 루트의 `python -m pip install .`을 실행합니다. Windows에서 비트맵 변환까지 쓰려면 `python -m pip install ".[images]"`로 설치합니다.
3. USB 수신기를 쓴다면 `kvmfollow devices`로 슬롯별 기기 ID를 확인합니다. 수신기 자체의 USB 제품 ID와 구분하세요. Linux에서만 직접 Bluetooth 연결도 지원합니다.
4. 항상 켜진 컴퓨터 한 대에서 [허브 예시](examples/hub.example.json)를 `~/.config/kvmfollow/hub.json`으로 복사합니다. 각 컴퓨터에는 [노드 예시](examples/node.example.json)를 `~/.config/kvmfollow/node.json`으로 복사합니다. 허브 컴퓨터에서도 키보드를 쓴다면 노드를 함께 실행합니다.
5. 예시의 루프백 주소를 허브의 사설 IPv4 주소로 바꾸고 모든 컴퓨터에 같은 토큰을 설정합니다. 노드마다 이름, 채널 번호, 기기 ID를 지정합니다.

**네트워크 주의사항** · 토큰과 메시지는 평문 TCP로 전달됩니다. 접근이 제한된 암호화 사설망에서 사용하고 포트를 인터넷에 공개하지 마세요. 토큰은 한 번만 생성해 설정 파일의 `CHANGE_ME`를 대체하거나 각 프로세스의 `KVMFOLLOW_TOKEN`으로 지정합니다.

```sh
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

허브에서 다음 명령을 실행합니다.

```sh
kvmfollow check hub
kvmfollow hub
```

각 컴퓨터의 별도 터미널에서 노드를 시작합니다.

```sh
kvmfollow check node
kvmfollow status
kvmfollow node
```

## 선택 기능

- **화면 전환** · Mac 한 대에만 [모니터 설정](README.md#optional-features)을 추가합니다. `m1ddc display list detailed`에서 일련번호를 확인하고 입력 코드를 채널별로 지정합니다. 생략한 채널에서는 입력을 유지합니다.
- **화면 깨우기** · macOS, Windows, GNOME에서 동작합니다. 화면 잠금은 유지되고 시스템 전체가 잠든 경우에는 별도 하드웨어 지원이 필요합니다. 끄려면 `wake_display`를 `false`로 설정합니다.
- **클립보드** · 기본값은 꺼짐입니다. 공유할 컴퓨터에서만 `clipboard`를 `true`로 설정합니다. 민감한 내용도 전달될 수 있습니다. 연결이 끊긴 사이 복사한 내용은 다시 전송되지 않습니다. macOS와 Windows에서는 Finder나 탐색기에서 복사한 파일도 내용째 공유합니다(최대 100개, 합계 16MB, 폴더 제외). 받은 파일은 `~/.cache/kvmfollow/files`에 최근 두 묶음만 보관합니다. macOS와 Windows에서 받은 이미지와 파일은 10분 뒤 클립보드와 디스크에서 지웁니다. 시간은 `clipboard_expire_minutes`(분)로 바꾸고 `0`이면 지우지 않습니다. 텍스트와 직접 복사한 내용은 지우지 않습니다. Mac에서 파일을 받지 않는 입력창이나 터미널에 붙여넣으면 파일 경로가 들어갑니다. 파일 공유는 허브와 양쪽 노드를 모두 업데이트해야 동작합니다.

Linux에서는 해당 hidraw 장치에 대한 읽기·쓰기 권한이 필요합니다. 클립보드 공유에는 GTK 3과 PyGObject가 필요하고 GNOME Wayland에서는 XWayland 브리지를 사용합니다. 기존 단일 파일 설치를 사용 중이라면 [이전 안내](CONTRIBUTING.md#migration)를 확인하세요.
