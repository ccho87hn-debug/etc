# 우리집 클라우드

라즈베리파이에서 돌리는 개인 파일 저장소. 같은 와이파이에 있는 폰과 PC 브라우저로 접속한다.
추가로 설치할 패키지는 없다 (Python 3만 있으면 된다).

## 설치

라즈베리파이에서, 이 폴더 안에서 실행한다. SSD가 `/mnt/ssd`에 마운트되어 있다고 가정한다.

```bash
sudo bash install.sh /mnt/ssd/cloud
```

SSD 없이 시험해보려면 `sudo bash install.sh ~/cloud`.

비밀번호를 정하면 접속 주소가 나온다. 파이를 켜면 자동으로 실행된다.

## 관리

| 할 일 | 명령 |
|---|---|
| 상태 보기 | `systemctl status pi-cloud` |
| 로그 보기 | `journalctl -u pi-cloud -n 50` |
| 업데이트, 비밀번호 변경 | 설치 명령을 다시 실행 |
| 제거 (파일은 남음) | `sudo systemctl disable --now pi-cloud` |

## 알아둘 점

- 집 안 전용이다. 통신이 암호화되지 않으므로 공유기에서 8080 포트를 열지 않는다. 사설 IP가 아닌 접속은 서버가 거절한다.
- 삭제한 파일은 되돌릴 수 없고 백업 기능도 없다. 중요한 파일은 다른 곳에도 보관한다.
- 비밀번호 하나를 같이 쓴다. 사용자별 계정은 없다.

## 테스트

```bash
python3 -m unittest
```
