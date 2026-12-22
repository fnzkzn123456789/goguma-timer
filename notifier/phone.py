"""안드로이드폰(Termux)처럼 집에서 늘 켜 두는 기기용 감시. 표준 라이브러리만 쓴다.

    python -m notifier.phone           감시 시작 (처음이면 설정부터 묻는다)
    python -m notifier.phone --setup   토큰·대화를 다시 설정
    python -m notifier.phone --autostart   전원이 켜질 때 자동 시작만 설정 (Termux:Boot 앱 필요)

토큰과 기록은 ~/.lotte-notifier 에만 저장하고 저장소 폴더에는 남기지 않는다.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from .cloud import BoundedLotteClient, LocalState, fresh_state, run_loop, validate_state
from .core import LotteClient, ServiceError, Telegram, now_kst

HOME = Path.home() / ".lotte-notifier"
SOURCE = Path(__file__).resolve().parents[1]
GITHUB_STATE = ("https://raw.githubusercontent.com/fnzkzn123456789/goguma-timer/"
                "notifier-state/notifier-state.json")
# 폰의 접속까지 막히지 않고 휴대폰 데이터로도 쓸 수 있도록 GitHub 감시보다 훨씬 적게 조회한다.
LOOP = {"interval": 300, "sweep_count": 2, "notice_refresh": 1800, "cinema_refresh": 21600,
        "settled_refresh": 3600, "max_pause": 1800, "max_failures": math.inf}


class Health:
    """확인 결과를 화면에 남기고, 문제가 이어지면 텔레그램으로 한 번만 알린다."""

    def __init__(self, telegram, alert_after=600, clock=time.monotonic, status=None):
        self.telegram, self.alert_after, self.clock = telegram, alert_after, clock
        self.since, self.alerted, self.status = None, False, status

    def note(self, text):
        line = say(text)
        if self.status:
            try:
                # 전원이 켜질 때 뒤에서 시작한 감시도 Termux를 열어 상태를 볼 수 있게 한다.
                self.status.write_text(line + "\n", encoding="utf-8")
            except OSError:
                pass

    def __call__(self, trouble, session):
        if trouble:
            self.since = self.clock() if self.since is None else self.since
            self.note(f"확인 실패: {trouble}")
            if not self.alerted and self.clock() - self.since >= self.alert_after:
                self.alerted = self.tell("⚠️ 무대인사 감시가 되지 않고 있습니다.\n\n"
                                         f"이유: {trouble}\n\n"
                                         "그동안 열리는 회차는 알림이 오지 않습니다. 계속 다시 시도하고, 돌아오면 알려드립니다.")
            return
        self.note(f"확인 완료 · 공지 {session.counts['events']}건 · 보낸 알림 "
                  f"{session.counts['sent'] + session.counts['prep']}건")
        self.since = None
        if self.alerted and self.tell("✅ 무대인사 감시가 다시 정상으로 돌아왔습니다."):
            self.alerted = False

    def tell(self, text):
        try:
            self.telegram.send(text)
            return True
        except ServiceError as exc:
            # 인터넷이 끊긴 동안에는 보낼 수 없다. 다음 확인에서 다시 보낸다.
            say(f"상태 알림을 보내지 못했습니다: {exc}")
            return False


def say(text):
    line = f"[{now_kst():%m-%d %H:%M}] {text}"
    print(line, flush=True)
    return line


def yes(read, question):
    return read(question + " (y/n): ").strip().lower() in {"y", "yes", "ㅛ", "네", "예"}


def write_private(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(temp, path)


def load_config(home):
    path = home / "config.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return str(data["token"]), str(data["chat"])
    except (OSError, ValueError, KeyError, TypeError):
        raise ServiceError("저장된 설정을 읽을 수 없습니다. --setup으로 다시 설정해 주세요.") from None


def connect(read):
    """토큰을 확인하고 알림 받을 대화를 고른다."""
    while True:
        token = read("봇 토큰을 붙여넣고 Enter: ").strip()
        try:
            Telegram(token).call("getMe")
            break
        except ServiceError as exc:
            print(f"토큰을 확인할 수 없습니다. 다시 붙여넣어 주세요. ({exc})")
    while True:
        read("텔레그램에서 내 봇 대화창을 열어 /start 를 보낸 뒤 Enter: ")
        try:
            chats = list(Telegram(token).chats().items())
        except ServiceError as exc:
            print(exc)
            continue
        if len(chats) == 1:
            chat = chats[0][0]
        elif chats:
            for number, (_, name) in enumerate(chats, 1):
                print(f"{number}. {name}")
            pick = read("알림 받을 대화 번호: ").strip()
            if not pick.isdigit() or not 1 <= int(pick) <= len(chats):
                continue
            chat = chats[int(pick) - 1][0]
        else:
            print("아직 받은 메시지가 없습니다.")
            continue
        try:
            Telegram(token, chat).send("✅ 폰 무대인사 알리미 연결 확인\n롯데시네마 · 서울/경기/인천 · 모든 영화")
        except ServiceError as exc:
            print(exc)
            continue
        return token, chat


def github_state():
    """GitHub 감시가 남긴 공개 기록. 막힌 뒤 열린 회차를 가려내는 데 쓴다."""
    try:
        with urllib.request.urlopen(GITHUB_STATE, timeout=20) as response:
            return validate_state(json.loads(response.read(2_000_001)))
    except (OSError, ValueError):
        raise ServiceError("GitHub 감시 기록을 가져오지 못했습니다.") from None


def setup(home, read=input):
    token, chat = connect(read)
    print("텔레그램 메시지를 보냈습니다. 휴대폰에 왔는지 확인해 주세요.")
    print(f"롯데시네마 접속 확인: 영화관 {len(LotteClient().cinemas())}곳")
    state, data = home / "state.json", None
    if not state.exists():
        data = fresh_state()
        if yes(read, "GitHub 감시가 막힌 동안 열린 회차도 지금 알려드릴까요? 여러 통이 올 수 있습니다"):
            data = github_state()
    if in_termux() and yes(read, "폰이 켜지거나 Termux를 열 때 감시가 자동으로 시작되게 할까요?"):
        autostart(Path.home())
    # 마지막에 저장한다. 중간에 그만두면 다음 실행에서 처음부터 다시 묻는다.
    if data is not None:
        LocalState(state).save(data)
    write_private(home / "config.json", json.dumps({"token": token, "chat": chat}))
    return token, chat


def in_termux():
    return "com.termux" in os.environ.get("PREFIX", "")


def autostart(user_home):
    """Termux를 열 때(.bashrc)와 전원이 켜질 때(Termux:Boot) 감시를 시작하게 한다."""
    bashrc = user_home / ".bashrc"
    text = bashrc.read_text(encoding="utf-8") if bashrc.exists() else ""
    if "notifier.phone" not in text:
        with bashrc.open("a", encoding="utf-8", newline="\n") as f:
            f.write(f"\n# 무대인사 알리미\n(cd '{SOURCE}' && python -m notifier.phone)\n")
    # Termux:Boot 앱이 전원이 켜진 뒤 이 폴더의 파일을 실행한다. 앱이 없으면 아무 일도 하지 않는다.
    boot = user_home / ".termux" / "boot" / "lotte-notifier"
    boot.parent.mkdir(parents=True, exist_ok=True)
    with boot.open("w", encoding="utf-8", newline="\n") as f:
        f.write(f"#!{os.environ.get('PREFIX', '/usr')}/bin/sh\n# 무대인사 알리미\ntermux-wake-lock\n"
                f"cd '{SOURCE}' && exec python -m notifier.phone > \"$HOME/.lotte-notifier/boot.log\" 2>&1\n")
    boot.chmod(0o700)


def lock(home):
    """감시가 두 개 돌아 알림이 두 번 가는 일을 막는다. 돌려받은 파일을 닫으면 풀린다."""
    home.mkdir(parents=True, exist_ok=True)
    handle = open(home / "lock", "w", encoding="utf-8")
    try:
        import fcntl
    except ImportError:  # Windows: 개발용으로만 실행한다.
        return handle
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError:
        handle.close()
        return None


def keep_awake():
    if shutil.which("termux-wake-lock"):
        subprocess.run(["termux-wake-lock"], check=False, timeout=20)


def watch(home, token, chat, loop=run_loop, sleep=time.sleep):
    """Ctrl+C로 멈출 때까지 감시한다. 예상하지 못한 오류가 나도 다시 시작한다."""
    telegram = Telegram(token, chat)
    health = Health(telegram, status=home / "status.txt")
    while True:
        try:
            loop(BoundedLotteClient(math.inf), LocalState(home / "state.json"), telegram,
                 deadline=math.inf, report=health, **LOOP)
        except KeyboardInterrupt:
            say("감시를 멈췄습니다.")
            return 0
        except ServiceError as exc:
            # 감시 기록이 손상된 경우. 임의로 초기화하지 않는다.
            say(str(exc))
            health.tell(f"⚠️ 무대인사 감시가 멈췄습니다.\n\n이유: {exc}")
            return 1
        except Exception as exc:
            say(f"예상하지 못한 오류 ({type(exc).__name__}). 1분 뒤 다시 시작합니다.")
            sleep(60)


def main(argv=None):
    parser = argparse.ArgumentParser(description="롯데시네마 무대인사 알리미 (늘 켜 두는 기기용)")
    parser.add_argument("--setup", action="store_true", help="텔레그램 연결을 다시 설정")
    parser.add_argument("--autostart", action="store_true", help="전원이 켜질 때 자동 시작을 설정")
    args = parser.parse_args(argv)
    if args.autostart:
        if not in_termux():
            print("자동 시작 설정은 안드로이드 Termux에서만 됩니다.", file=sys.stderr)
            return 1
        autostart(Path.home())
        print("자동 시작을 설정했습니다. Termux:Boot 앱을 설치하고 한 번 열어 주세요.")
        return 0
    held = lock(HOME)
    if held is None:
        print("무대인사 감시가 이미 돌고 있습니다. 마지막 상태:")
        status = HOME / "status.txt"
        print(status.read_text(encoding="utf-8").strip() if status.exists() else "아직 첫 확인 중입니다.")
        return 0
    try:
        config = None if args.setup else load_config(HOME)
        token, chat = config or setup(HOME)
        keep_awake()
        say("감시를 시작합니다. 멈추려면 Ctrl+C를 누르세요.")
        return watch(HOME, token, chat)
    except ServiceError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\n그만두었습니다.")
        return 0
    finally:
        held.close()


if __name__ == "__main__":
    raise SystemExit(main())
