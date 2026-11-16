"""対話式で .env を埋めて、Botを起動する。

    cd ~/receipt-kakeibo-bot && .venv/bin/python scripts/setup_env.py

トークンとAPIキーは画面に表示されない（貼り付けてEnter）。空Enterで今の値のまま。
"""
import asyncio
import getpass
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = ROOT / ".env"
sys.path.insert(0, str(ROOT))

ID_FIELDS = [
    ("GUILD_ID", "サーバーID"),
    ("OWNER_ID", "自分のユーザーID"),
    ("RECEIPT_CHANNEL_ID", "#receipt のチャンネルID"),
    ("REPORT_CHANNEL_ID", "#report のチャンネルID"),
    ("ALERT_CHANNEL_ID", "#alert のチャンネルID"),
]


def read_env() -> tuple[list[str], dict[str, str]]:
    lines = ENV.read_text().splitlines() if ENV.exists() else []
    vals = {}
    for ln in lines:
        if "=" in ln and not ln.lstrip().startswith("#"):
            k, v = ln.split("=", 1)
            vals[k.strip()] = v.split("#", 1)[0].strip()
    return lines, vals


def write_env(lines: list[str], new: dict[str, str]) -> None:
    out, done = [], set()
    for ln in lines:
        k = ln.split("=", 1)[0].strip() if "=" in ln and not ln.lstrip().startswith("#") else None
        if k in new:
            out.append(f"{k}={new[k]}")
            done.add(k)
        else:
            out.append(ln)
    out += [f"{k}={v}" for k, v in new.items() if k not in done]
    ENV.write_text("\n".join(out) + "\n")
    os.chmod(ENV, 0o600)


def ask(label: str, current: str, secret: bool = False, digits: bool = False) -> str | None:
    """入力された値を返す。空Enterで今の値のままなら None。"""
    while True:
        prompt = f"{label}{'（設定済み）' if current else ''}: "
        v = (getpass.getpass(prompt) if secret else input(prompt)).strip()
        if not v:
            if current:
                return None
            print("  → 必須です")
            continue
        if digits and not v.isdigit():
            print("  → 数字だけのIDを入れてください（右クリック →「IDをコピー」）")
            continue
        return v


def check_discord(token: str) -> str | None:
    req = urllib.request.Request("https://discord.com/api/v10/users/@me", headers={
        "Authorization": f"Bot {token}", "User-Agent": "DiscordBot (receipt-kakeibo-bot, 1.0)"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r).get("username")
    except urllib.error.HTTPError:
        return None


def check_anthropic(key: str) -> bool:
    import anthropic
    try:
        anthropic.Anthropic(api_key=key).models.list(limit=1)
        return True
    except anthropic.AuthenticationError:
        return False


def find_gemini_model(key: str, preferred: str) -> str | None:
    """使える Flash モデルを探し、レシート用の出力形式で実際に1回呼んで確かめる。"""
    from kakeibo.ai import AIError
    from kakeibo.ai_gemini import GeminiAI, pick_flash_model
    try:
        candidates = pick_flash_model(key)
    except Exception as e:
        print(f"❌ Gemini の APIキーでモデル一覧を取れませんでした: {e}")
        return None
    if preferred:
        candidates = [preferred] + [c for c in candidates if c != preferred]
    print("  候補: " + ", ".join(candidates[:5]))
    for name in candidates[:5]:
        print(f"  {name} を試しています…（最大60秒）", flush=True)
        ai = GeminiAI(key, name, timeout_s=60, attempts=1)
        try:
            raw, _ = asyncio.run(_probe(ai))
            if isinstance(raw, dict) and "lines" in raw:
                return name
            print(f"  {name}: 出力の形が違いました")
        except AIError as e:
            print(f"  {name}: 使えません（{e}）")
        except Exception as e:
            print(f"  {name}: 使えません（{type(e).__name__}: {e}）")
    return None


async def _probe(ai):
    # テキストだけのダミーレシートで、出力形式が通るかを確かめる（無料枠を1回使う）
    from kakeibo.ai import EXTRACT_SCHEMA, EXTRACT_SYSTEM
    text = await ai._generate(system=EXTRACT_SYSTEM, schema=EXTRACT_SCHEMA, max_tokens=4000,
                              contents=["テストマート 2026/11/10\n牛乳 ※ 198\n合計 ¥198\n現金"])
    return json.loads(text), text


def main() -> int:
    lines, cur = read_env()
    new: dict[str, str] = {}
    print("空Enterで今の値のまま。トークンとAPIキーは入力しても表示されません。\n")

    v = ask("Discord のBotトークン", cur.get("DISCORD_TOKEN", ""), secret=True)
    if v:
        new["DISCORD_TOKEN"] = v

    provider = cur.get("AI_PROVIDER") or "gemini"
    while True:
        v = input(f"使うAI 1) Gemini（無料枠） 2) Claude（有料）［今: {provider}］: ").strip()
        if not v:
            break
        if v in ("1", "2"):
            provider = "gemini" if v == "1" else "claude"
            break
    new["AI_PROVIDER"] = provider

    if provider == "gemini":
        v = ask("Gemini の APIキー（aistudio.google.com で取得）", cur.get("GEMINI_API_KEY", ""), secret=True)
        if v:
            new["GEMINI_API_KEY"] = v
    else:
        v = ask("Claude の APIキー", cur.get("ANTHROPIC_API_KEY", ""), secret=True)
        if v:
            new["ANTHROPIC_API_KEY"] = v

    for key, label in ID_FIELDS:
        v = ask(label, cur.get(key, ""), digits=True)
        if v:
            new[key] = v

    def val(k):
        return new.get(k, cur.get(k, ""))

    print("\n確認中…")
    name = check_discord(val("DISCORD_TOKEN"))
    if not name:
        print("❌ Discordのトークンが正しくありません。Developer Portal → Bot → Reset Token でやり直してください。")
        return 1
    print(f"✅ Discord: {name} としてログインできます")

    if provider == "gemini":
        model = find_gemini_model(val("GEMINI_API_KEY"), cur.get("GEMINI_MODEL", ""))
        if not model:
            print("❌ 使える Gemini のモデルが見つかりませんでした。APIキーを確認してください。")
            return 1
        new["GEMINI_MODEL"] = model
        print(f"✅ Gemini: {model} で読み取りの形式が通りました")
    else:
        if not check_anthropic(val("ANTHROPIC_API_KEY")):
            print("❌ Claude の APIキーが正しくありません。")
            return 1
        print("✅ Claude API: キーは有効です")

    write_env(lines, new)
    print(f"✅ {ENV} に保存しました（権限600）")

    for cmd in (["systemctl", "--user", "enable", "kakeibo-bot"],
                ["systemctl", "--user", "restart", "kakeibo-bot"]):
        subprocess.run(cmd, check=False)
    print("\nBotを起動しました。ログ（Ctrl+Cで抜ける。Botは止まりません）:\n")
    subprocess.run(["journalctl", "_SYSTEMD_USER_UNIT=kakeibo-bot.service", "-f", "-n", "20", "-o", "cat"], check=False)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print()
