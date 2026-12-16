#!/usr/bin/env python3
"""freehp.jp のホームページ出来判定を Jev（TypeSafe AI）で行う。

生成したホームページ（HTML）のテキストを Jev に渡し、型付き質問で
判定確率を受け取る。自信が高い判定は自動で通し、自信が低いものと
不合格のものだけ人が見る（accept when confident, escalate when unsure）。

料金表記のような数字のチェックは Jev が弱いので、check_pricing.py 側で行う。

APIキーは ~/.freehp-jev/.env の JEV_API_KEY=... から読み込み、
ログ・標準出力には一切表示しない。

使い方:
    python3 jev_judge.py --dry-run path/to/page.html   # 質問だけ表示（APIを呼ばない）
    python3 jev_judge.py path/to/page.html             # 実際に判定する
    python3 jev_judge.py --threshold 0.9 page.html     # 自動通過のしきい値を上げる

終了コード: 0=自動通過OK / 1=要・人の確認 / 2=実行エラー
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ENV_PATH = Path.home() / ".freehp-jev" / ".env"
DEFAULT_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
DEFAULT_MODEL = "typesafe/jev-1.14"  # しきい値を固定するためバージョン固定
DEFAULT_THRESHOLD = 0.8

# 判定質問。1問に1つのことだけ聞く（Jev は質問を字義どおり読む）。
# kind: noul=はい/いいえの確率、score=段階評価、choice=ラベル選択
QUESTIONS: tuple[dict, ...] = (
    {
        "id": "kari_bunsho_meiki",
        "kind": "noul",
        "question": "このページには、文章が仮のもの（見本）であることが明記されていますか？",
        "pass_when": True,  # 明記ありで合格。実在店舗の正式ページでは不要な場合がある
        "required": False,
    },
    {
        "id": "ng_gyoshu",
        "kind": "noul",
        "question": "このページは医療機関（病院・クリニック・歯科・薬局など）のホームページですか？",
        "pass_when": False,  # 医療は見本を作らない業種
        "required": True,
    },
    {
        "id": "bunsho_shizen",
        "kind": "score",
        "question": "このページの文章は、日本語として自然で、お店の紹介として違和感がありませんか？",
        "levels": ["不自然で読めない", "ところどころ不自然", "おおむね自然", "自然でそのまま使える"],
        "pass_min_level": 2,  # 0始まり。「おおむね自然」以上で合格
        "required": True,
    },
    {
        "id": "renraku_dosen",
        "kind": "noul",
        "question": "このページには、お客さんがお店に連絡・来店するための情報（電話番号、住所、地図、予約や問い合わせの導線のいずれか）が含まれていますか？",
        "pass_when": True,
        "required": True,
    },
    {
        "id": "honnin_gonin",
        "kind": "noul",
        "question": "このページには、実在しない実績・資格・口コミを本物らしく見せる表現が含まれていますか？",
        "pass_when": False,
        "required": True,
    },
)


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            text = data.strip()
            if text:
                self.parts.append(text)


def extract_text(html: str) -> str:
    parser = TextExtractor()
    parser.feed(html)
    return "\n".join(parser.parts)


def load_api_key() -> str | None:
    if not ENV_PATH.is_file():
        return None
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("JEV_API_KEY="):
            return line.split("=", 1)[1].strip() or None
    return None


def build_request(text: str, model: str) -> dict:
    questions = []
    for q in QUESTIONS:
        item = {"id": q["id"], "type": q["kind"], "question": q["question"]}
        if q["kind"] == "score":
            item["levels"] = q["levels"]
        questions.append(item)
    return {"model": model, "state": text[:30000], "questions": questions}


def call_jev(endpoint: str, api_key: str, payload: dict) -> dict:
    req = Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def judge(answers: dict, threshold: float) -> tuple[bool, list[str]]:
    """answers: {question_id: {"probability": float} or {"level": float, "confidence": float}}"""
    ok = True
    lines: list[str] = []
    for q in QUESTIONS:
        ans = answers.get(q["id"])
        if ans is None:
            lines.append(f"? {q['id']}: 回答なし → 人が確認")
            ok = False
            continue
        if q["kind"] == "noul":
            prob_true = float(ans.get("probability", 0.0))
            prob_pass = prob_true if q["pass_when"] else 1.0 - prob_true
            verdict = "合格" if prob_pass >= threshold else ("不合格" if prob_pass <= 1 - threshold else "自信なし")
            lines.append(f"{'○' if verdict == '合格' else '×'} {q['id']}: {verdict}（合格確率 {prob_pass:.2f}）")
            if verdict != "合格" and q["required"]:
                ok = False
        elif q["kind"] == "score":
            level = float(ans.get("level", 0.0))
            confidence = float(ans.get("confidence", 0.0))
            passed = level >= q["pass_min_level"] and confidence >= threshold
            lines.append(
                f"{'○' if passed else '×'} {q['id']}: レベル {level:.2f} / {len(q['levels']) - 1}（自信 {confidence:.2f}）"
            )
            if not passed and q["required"]:
                ok = False
    return ok, lines


def main() -> int:
    ap = argparse.ArgumentParser(description="Jev でホームページの出来を判定する")
    ap.add_argument("html", help="判定する HTML ファイル")
    ap.add_argument("--dry-run", action="store_true", help="APIを呼ばず質問だけ表示")
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    ap.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    args = ap.parse_args()

    path = Path(args.html)
    if not path.is_file():
        print(f"ファイルがありません: {path}", file=sys.stderr)
        return 2
    text = extract_text(path.read_text(encoding="utf-8", errors="replace"))
    payload = build_request(text, args.model)

    if args.dry_run:
        print(f"対象: {path}（テキスト {len(text)} 文字）")
        print(f"モデル: {args.model} / しきい値: {args.threshold}")
        for q in QUESTIONS:
            print(f"- [{q['kind']}] {q['id']}: {q['question']}")
        return 0

    api_key = load_api_key()
    if not api_key:
        print(f"APIキーがありません。{ENV_PATH} に JEV_API_KEY=... を書いてください。", file=sys.stderr)
        return 2
    try:
        result = call_jev(args.endpoint, api_key, payload)
    except (HTTPError, URLError) as e:
        print(f"Jev API エラー: {e}", file=sys.stderr)
        return 2

    answers = result.get("answers", {})
    if isinstance(answers, list):
        answers = {a.get("id"): a for a in answers}
    ok, lines = judge(answers, args.threshold)
    for line in lines:
        print(line)
    print("判定: 自動通過OK" if ok else "判定: 人が確認してください")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
