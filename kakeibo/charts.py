"""matplotlib で PNG を作って Discord に貼る。"""
from __future__ import annotations

import io
from datetime import date

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib import font_manager  # noqa: E402

# 固定順の分類色（順番を入れ替えない）
SERIES = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#6250d6", "#e34948"]
OTHER = "#a3a29c"
SURFACE = "#fcfcfb"
TEXT = "#0b0b0b"
TEXT2 = "#52514e"
GRID = "#e4e3df"

_JP_FONTS = ["Noto Sans CJK JP", "Noto Sans JP", "IPAexGothic", "IPAGothic", "TakaoGothic",
             "Hiragino Sans", "Yu Gothic", "Meiryo", "Noto Serif CJK JP", "Droid Sans Fallback"]
_available = {f.name for f in font_manager.fontManager.ttflist}
plt.rcParams["font.family"] = [f for f in _JP_FONTS if f in _available] + ["sans-serif"]
plt.rcParams.update({
    "figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "savefig.facecolor": SURFACE,
    "axes.edgecolor": GRID, "axes.labelcolor": TEXT2, "xtick.color": TEXT2, "ytick.color": TEXT2,
    "text.color": TEXT, "axes.spines.top": False, "axes.spines.right": False,
    "axes.titlesize": 13, "axes.titleweight": "bold", "axes.titlelocation": "left",
})


def _png(fig) -> io.BytesIO:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight")
    plt.close(fig)
    buf.seek(0)
    return buf


def _yen(v: float, _pos=None) -> str:
    return f"¥{v:,.0f}"


def category_pie(data: list[tuple[str, int]], title: str, color_of: dict[str, str]) -> io.BytesIO | None:
    """カテゴリ別の円グラフ。色はカテゴリに固定（順位で塗り替えない）。7件を超えたら「その他」にまとめる。"""
    data = [(n, v) for n, v in data if v > 0]
    if not data:
        return None
    # 金額上位6カテゴリを個別に、残りと「その他」は1枚にまとめる
    named = [(n, v) for n, v in data if n not in ("その他", "未分類")]
    rest = sum(v for n, v in data if n in ("その他", "未分類")) + sum(v for _, v in named[6:])
    named = named[:6]
    # 色はカテゴリに固定。9番目以降のカテゴリは、このグラフで使われていない色を借りる
    colors = [color_of.get(n, OTHER) for n, _ in named]
    free = [c for c in SERIES if c not in colors]
    colors = [c if c != OTHER else free.pop(0) for c in colors]
    data = named + ([("その他", rest)] if rest else [])
    colors += [OTHER] if rest else []
    values = [v for _, v in data]
    total = sum(values)
    fig, ax = plt.subplots(figsize=(7, 4.6))
    wedges, _ = ax.pie(values, colors=colors, startangle=90, counterclock=False,
                       wedgeprops={"linewidth": 2, "edgecolor": SURFACE})
    ax.legend(wedges, [f"{n}  ¥{v:,}（{v / total * 100:.0f}%）" for n, v in data],
              loc="center left", bbox_to_anchor=(1.0, 0.5), frameon=False, fontsize=10)
    ax.set_title(title)
    ax.axis("equal")
    return _png(fig)


def daily_bars(data: list[tuple[date, int]], title: str) -> io.BytesIO | None:
    if not any(v for _, v in data):
        return None
    fig, ax = plt.subplots(figsize=(8, 3.6))
    xs = [d.day for d, _ in data]
    ax.bar(xs, [v for _, v in data], color=SERIES[0], width=0.7)
    ax.yaxis.set_major_formatter(_yen)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    ax.set_xticks([x for x in xs if x == 1 or x % 5 == 0])
    ax.set_xlabel("日")
    ax.set_title(title)
    peak = max(data, key=lambda t: t[1])
    ax.annotate(f"¥{peak[1]:,}", (peak[0].day, peak[1]), textcoords="offset points", xytext=(0, 4),
                ha="center", fontsize=9, color=TEXT2)
    return _png(fig)


def payment_bars(data: list[tuple[str, int]], title: str) -> io.BytesIO | None:
    data = [(n, v) for n, v in data if v > 0]
    if not data:
        return None
    fig, ax = plt.subplots(figsize=(7, 0.5 * len(data) + 1.2))
    names = [n for n, _ in data][::-1]
    vals = [v for _, v in data][::-1]
    bars = ax.barh(names, vals, color=SERIES[0], height=0.6)
    ax.xaxis.set_major_formatter(_yen)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for b, v in zip(bars, vals):
        ax.text(b.get_width(), b.get_y() + b.get_height() / 2, f"  ¥{v:,}", va="center",
                fontsize=9, color=TEXT2)
    ax.set_xlim(0, max(vals) * 1.2)
    ax.set_title(title)
    return _png(fig)


def category_colors(category_names: list[str]) -> dict[str, str]:
    """カテゴリの並び順で色を固定する。"その他" と 9番目以降はグレー。"""
    out = {}
    i = 0
    for n in category_names:
        if n == "その他":
            out[n] = OTHER
            continue
        out[n] = SERIES[i] if i < len(SERIES) else OTHER
        i += 1
    out["ほか"] = OTHER
    out["未分類"] = OTHER
    return out
