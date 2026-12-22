from __future__ import annotations

"""Deterministic Korean natural-language request -> Strategy DSL compiler.

This is the first layer of the natural-language workflow described in
AGENTS.md section 17. It performs no free-form NLP and no model reasoning:

* every phrase it understands is matched by a fixed rule in this file or by a
  registered factor alias in ``strategy_dsl_aliases.py``;
* every default it fills in is returned as an explicit assumption;
* ambiguous phrases (for example bare "모멘텀") return ``needs_clarification``
  with the registered options instead of picking one;
* concepts that the Strategy DSL cannot represent return ``capability_gap``;
* any remaining phrase it cannot read is reported, never silently ignored.

A successful result is a Strategy DSL document that already passed the strict
runtime input validator (``StrategySpec.from_dict``). Data readiness is still
the job of preflight and the checked runner; this module never reads PIT data
except the latest KRX session date, which is used only for relative periods.
"""

from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable
import argparse
import hashlib
import json
import re
import sys
import unicodedata

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, SCRIPT_DIR.as_posix())

from strategy_dsl import SCHEMA_VERSION, StrategySpec  # noqa: E402
from strategy_dsl_aliases import ALIAS_RULES, resolve_factor_alias  # noqa: E402

COMPILER_VERSION = "1"
ROOT = SCRIPT_DIR.parent

STATUS_OK = "ok"
STATUS_NEEDS_CLARIFICATION = "needs_clarification"
STATUS_CAPABILITY_GAP = "capability_gap"
EXIT_CODES = {STATUS_OK: 0, STATUS_CAPABILITY_GAP: 2, STATUS_NEEDS_CLARIFICATION: 5}

DEFAULT_POSITIONS = 20
DEFAULT_YEARS = 5
DEFAULT_INITIAL_CAPITAL = 10_000_000.0
# Same fixed-bps scenario as the repository's existing DSL examples.
DEFAULT_COSTS = {"commission_bps": 1.5, "sell_tax_bps": 15.0, "spread_bps": 3.0, "slippage_bps": 5.0}
DART_LEGACY_MONTHS = {4, 10}

SEP = r"[\s_\-./]*"


@dataclass
class Gap:
    kind: str  # capability_gap | needs_clarification
    phrase: str
    reason: str
    options: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "phrase": self.phrase, "reason": self.reason}
        if self.options:
            out["options"] = list(self.options)
        return out


class _Text:
    """Request text with consumed spans, so every phrase is read at most once."""

    def __init__(self, text: str) -> None:
        self.text = unicodedata.normalize("NFKC", text)
        self.used = [False] * len(self.text)

    def finditer(self, pattern: str | re.Pattern) -> list[re.Match]:
        rx = re.compile(pattern, re.IGNORECASE) if isinstance(pattern, str) else pattern
        # Consumed characters are masked so a match can never reuse them.
        masked = "".join("\x00" if u else c for c, u in zip(self.text, self.used))
        return [m for m in rx.finditer(masked) if m.end() > m.start() and "\x00" not in m.group(0)]

    def consume(self, start: int, end: int) -> None:
        for i in range(start, end):
            self.used[i] = True

    def leftover(self) -> str:
        return "".join(" " if u else c for c, u in zip(self.text, self.used))


# --------------------------------------------------------------------------
# Fixed vocabularies
# --------------------------------------------------------------------------

UNSUPPORTED_RULES: tuple[tuple[str, str], ...] = (
    (r"(?:코스피|KOSPI)\s*200|(?:코스닥|KOSDAQ)\s*150",
     "지수 구성종목으로 대상을 제한하는 기능은 없습니다(과거 편입 이력 자료 없음). 비교 지수로는 쓸 수 있습니다."),
    (r"손절|스탑\s*로스|stop\s*loss", "손절(stop loss) 규칙은 Strategy DSL에 없습니다."),
    (r"익절|이익\s*실현|take\s*profit", "목표수익 도달 시 매도(익절) 규칙은 Strategy DSL에 없습니다."),
    (r"트레일링", "트레일링 스탑은 Strategy DSL에 없습니다."),
    (r"공매도|숏|short|롱\s*숏|long\s*short", "롱숏·공매도는 지원하지 않습니다. 롱온리만 가능합니다."),
    (r"레버리지|신용|미수|leverage", "레버리지·신용 매수는 지원하지 않습니다."),
    (r"시가\s*총액\s*가중|시총\s*가중|가치\s*가중|팩터\s*가중|비중\s*차등|market[\s-]*cap[\s-]*weight",
     "동일가중만 지원합니다(시가총액·팩터 가중 미지원)."),
    (r"시가\s*(?:에|로)\s*(?:매수|매도|체결)|익일\s*시가|다음\s*날\s*시가|vwap|장중",
     "체결은 신호일 다음 거래일 이후 종가만 지원합니다(시가·VWAP 미지원)."),
    (r"(?<![A-Za-z])etf(?![A-Za-z])|자산\s*배분|채권|(?<![가-힣])금\s*투자|달러|미국|나스닥|s\s*&\s*p|해외",
     "현재 자연어 실행은 코스피·코스닥 개별 주식만 지원합니다(ETF·자산배분 DSL 미지원)."),
    (r"배당", "배당수익률 등 배당 팩터는 등록돼 있지 않습니다."),
    (r"부채\s*비율|영업\s*이익|매출\s*성장|이익\s*성장|성장률|gp\s*/?\s*a|f\s*-?\s*score|피오트로스키|ncav|청산\s*가치",
     "요청한 재무 지표는 아직 등록된 팩터 목록에 없습니다."),
    (r"일\s*마다|매일|매주|주간|일간|daily|weekly", "리밸런싱은 월 단위(선택한 달의 마지막 거래일)만 지원합니다."),
    (r"또는|혹은|(?<![A-Za-z])or(?![A-Za-z])", "'또는' 조건(OR)은 지원하지 않습니다. 모든 조건은 함께(AND) 적용됩니다."),
)

AMBIGUOUS_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (r"모멘텀|momentum|추세|상승률", "기간을 정해 주세요.",
     ("12-1 모멘텀", "6-1 모멘텀", "3-1 모멘텀", "12-0 모멘텀")),
    (r"저\s*변동성|변동성|volatility", "기간을 정해 주세요.",
     ("3개월 변동성", "6개월 변동성", "12개월 변동성")),
    (r"(?<![A-Za-z])PER(?![A-Za-z])|(?<![A-Za-z])P\s*/\s*E(?![A-Za-z])|주가\s*수익\s*비율", "연간 PER은 없고 분기 이익 기준만 있습니다.",
     ("분기 EP (분기 순이익/시가총액, 높을수록 저평가)", "슈퍼가치 PER (분기 PER 프록시)")),
    (r"(?<![A-Za-z])(?:PSR|P\s*/\s*S)(?![A-Za-z])", "연간 PSR은 없고 분기 매출 기준만 있습니다.",
     ("분기 SP (분기 매출/시가총액)", "슈퍼가치 PSR (분기 PSR 프록시)")),
    (r"(?<![A-Za-z])(?:PCR|P\s*/\s*CF?)(?![A-Za-z])", "연간 PCR은 없고 분기 현금흐름 기준만 있습니다.",
     ("분기 CFP (분기 영업현금흐름/시가총액)", "슈퍼가치 PCR (분기 PCR 프록시)")),
    (r"(?<![A-Za-z])ROE(?![A-Za-z])|자기\s*자본\s*이익률", "분기 ROE만 등록돼 있습니다.", ("분기 ROE",)),
    (r"순이익률|이익률|마진", "분기 기준만 등록돼 있습니다.", ("분기 순이익률", "분기 OCF 마진")),
    (r"가치\s*지표|가치주|저평가|밸류|value", "가치지표를 하나 이상 골라 주세요.",
     ("PBR", "분기 EP", "분기 CFP", "분기 SP")),
    (r"퀄리티|우량|수익성|quality", "수익성 지표를 골라 주세요.",
     ("분기 ROE", "분기 순이익률", "분기 OCF 마진")),
)

LOW_WORDS = r"낮(?:은|을\s*수록|고|게|아야|으면)?|작(?:은|을\s*수록|고|게)?|적(?:은|을\s*수록|고|게)?|하위|저|low(?:er|est)?"
HIGH_WORDS = r"높(?:은|을\s*수록|고|게|아야|으면)?|크(?:고|게)?|큰|클\s*수록|많(?:은|을\s*수록|고)?|상위|고|high(?:er|est)?"

BENCHMARK_SYMBOLS = (
    (r"코스닥\s*150|KOSDAQ\s*150", "KOSDAQ150"),
    (r"코스피\s*200|KOSPI\s*200", "KOSPI200"),
    (r"코스닥(?:\s*지수)?|KOSDAQ", "KOSDAQ"),
    (r"코스피(?:\s*지수)?|KOSPI", "KOSPI"),
)

FILLER_WORDS = {
    "백테스트", "백테스팅", "테스트", "시뮬레이션", "해줘", "해주세요", "해줄래", "해봐", "해", "줘", "돌려줘", "돌려", "보여줘",
    "알려줘", "전략", "종목", "주식", "종목들", "고르기", "고르고", "골라", "골라서", "고른", "고른다", "선택", "선택해서",
    "선정", "뽑아", "뽑아서", "뽑고", "매수", "사고", "사서", "산다", "투자", "투자하는", "투자해서", "보유", "포트폴리오",
    "동일가중", "동일", "비중", "똑같이", "균등", "균등하게", "동일하게", "리밸런싱", "리밸런스", "교체", "재조정", "기준", "순위", "순서",
    "랭킹", "점수", "합산", "합산해서", "합산해", "합쳐서", "합쳐", "결합", "결합해서", "조합", "조합해서", "섞어서", "그리고", "및",
    "또", "대상", "중", "중에서", "시장", "전체", "전종목", "기간", "동안", "하는", "하고", "한", "할", "것", "때",
    "각", "각각", "경우", "개", "회", "번", "씩", "우선", "위주", "순", "순으로", "으로", "로", "에서", "부터", "까지", "을",
    "를", "이", "가", "은", "는", "와", "과", "의", "에", "도", "만", "고", "해서", "하여", "다음", "마다", "모두", "함께",
    "같이", "조건", "조건으로", "팩터", "지표", "factor", "backtest", "please", "the", "and", "with", "top", "stocks",
    "이용", "이용해서", "사용", "사용해서", "써서", "써", "비교", "비교해줘", "결과", "수익률", "성과", "이상", "수준", "정도",
    "후", "하면", "면", "하자", "하기", "만들어", "만들어줘", "만들기", "포함", "다", "그", "저것", "이것", "에서는",
    "상장", "상장된", "상장사", "기업", "회사", "회사들", "기업들",
}
PARTICLES = ("해주세요", "해줘요", "해줄래", "해줘", "해봐", "해라", "하는", "해", "에서는", "에서", "으로", "부터", "까지", "마다", "하고", "해서", "하여", "이고", "이며", "으면", "과", "와",
             "을", "를", "이", "가", "은", "는", "로", "의", "에", "도", "만", "고", "들")


def _is_filler(token: str) -> bool:
    t = token.casefold()
    if not t or t in FILLER_WORDS:
        return True
    for p in PARTICLES:
        if t.endswith(p) and len(t) > len(p) and t[: -len(p)] in FILLER_WORDS:
            return True
    return False


def _alias_pattern(term: str) -> str:
    chars = [c for c in unicodedata.normalize("NFKC", term) if not re.match(r"[\s_\-./]", c)]
    body = SEP.join(re.escape(c) for c in chars)
    # Do not match a Latin alias inside a longer Latin word (e.g. "size" in "sizes").
    if chars and chars[0].isascii() and chars[0].isalnum():
        body = r"(?<![A-Za-z0-9])" + body
    if chars and chars[-1].isascii() and chars[-1].isalnum():
        body = body + r"(?![A-Za-z0-9])"
    return body


ALIAS_TERMS: tuple[tuple[str, re.Pattern], ...] = tuple(
    (term, re.compile(_alias_pattern(term), re.IGNORECASE))
    for term in sorted({t for rule in ALIAS_RULES for t in rule.terms},
                       key=lambda t: (-len(re.sub(r"[\s_\-./]", "", t)), t))
)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def latest_krx_session(root: Path = ROOT) -> date:
    """Latest session in the repository KRX panel (used only for relative periods)."""
    import pyarrow.parquet as pq

    files = sorted((root / "data/krx_equities/yearly").glob("marcap-*.parquet"))
    if not files:
        raise FileNotFoundError("no KRX yearly panel found")
    col = pq.read_table(files[-1], columns=["Date"]).column("Date").to_pandas()
    return col.max().date()


def _number(value: str) -> float:
    return float(value.replace(",", ""))


def _krw(amount: str, unit: str) -> float:
    unit = unit.replace(" ", "")
    scale = {"조": 1e12, "천억": 1e11, "억": 1e8, "천만": 1e7, "백만": 1e6, "만": 1e4, "원": 1.0}[unit]
    return _number(amount) * scale


def _direction_from(word: str) -> str | None:
    w = word.strip()
    if not w:
        return None
    if re.fullmatch(LOW_WORDS, w, re.IGNORECASE):
        return "낮은"
    if re.fullmatch(HIGH_WORDS, w, re.IGNORECASE):
        return "높은"
    return None


# --------------------------------------------------------------------------
# Compiler
# --------------------------------------------------------------------------

@dataclass
class _State:
    text: _Text
    data_end: date
    gaps: list[Gap] = field(default_factory=list)
    interpretation: list[dict[str, str]] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    markets: list[str] = field(default_factory=list)
    filters: list[dict[str, Any]] = field(default_factory=list)
    factors: list[dict[str, Any]] = field(default_factory=list)
    positions: int | None = None
    deciles: bool = False
    months: list[int] | None = None
    start: date | None = None
    end: date | None = None
    benchmark: str | None = None
    initial_capital: float | None = None
    gross_only: bool = False

    def note(self, phrase: str, meaning: str) -> None:
        self.interpretation.append({"phrase": phrase.strip(), "meaning": meaning})


def _parse_unsupported(st: _State) -> None:
    for pattern, reason in UNSUPPORTED_RULES:
        for m in st.text.finditer(pattern):
            st.gaps.append(Gap(STATUS_CAPABILITY_GAP, m.group(0), reason))
            st.text.consume(*m.span())


def _parse_benchmark(st: _State) -> None:
    for sym_pattern, symbol in BENCHMARK_SYMBOLS:
        pattern = (rf"(?:벤치\s*마크\s*(?:는|를|로|은)?\s*(?:{sym_pattern})(?:\s*(?:로|으로|와|과))?)"
                   rf"|(?:(?:{sym_pattern})\s*(?:지수)?\s*(?:와|과|랑)?\s*(?:대비|비교(?:해서|해|하여)?|벤치\s*마크(?:로)?))")
        for m in st.text.finditer(pattern):
            if st.benchmark and st.benchmark != symbol:
                st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, m.group(0), "비교 지수는 하나만 고를 수 있습니다.",
                                   ["KOSPI", "KOSDAQ", "KOSPI200", "KOSDAQ150"]))
            st.benchmark = symbol
            st.note(m.group(0), f"비교 지수 {symbol} (배당 미포함 가격지수)")
            st.text.consume(*m.span())


YM = r"((?:19|20)\d{2})\s*(?:년\s*(\d{1,2})\s*월|[.\-/](\d{2})(?!\d)|년)?"


def _ym(m: re.Match, offset: int) -> tuple[int, int | None]:
    year = int(m.group(offset))
    month = m.group(offset + 1) or m.group(offset + 2)
    return year, (int(month) if month else None)


def _first_day(year: int, month: int | None) -> date:
    return date(year, month or 1, 1)


def _last_day(year: int, month: int | None) -> date:
    if month is None or month == 12:
        return date(year, 12, 31)
    return date(year, month + 1, 1) - timedelta(days=1)


def _label(year: int, month: int | None) -> str:
    return f"{year}년 {month}월" if month else f"{year}년"


def _parse_period(st: _State) -> None:
    d_end = st.data_end
    now_words = r"(?:현재|지금|최근|오늘)"

    def valid(month: int | None, phrase: str) -> bool:
        if month is not None and not 1 <= month <= 12:
            st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, phrase, "월은 1~12 사이여야 합니다."))
            return False
        return True

    for m in st.text.finditer(rf"{YM}\s*(?:부터|~|–|-|에서)\s*{YM}\s*(?:까지)?")[:1]:
        (y1, m1), (y2, m2) = _ym(m, 1), _ym(m, 4)
        if valid(m1, m.group(0)) and valid(m2, m.group(0)):
            st.start, st.end = _first_day(y1, m1), _last_day(y2, m2)
            st.note(m.group(0), f"기간 {_label(y1, m1)}~{_label(y2, m2)}")
        st.text.consume(*m.span())
    for m in st.text.finditer(rf"{YM}\s*부터\s*(?:{now_words}\s*까지)?"):
        y, mo = _ym(m, 1)
        if st.start is None and valid(mo, m.group(0)):
            st.start = _first_day(y, mo)
            if st.end is None and re.search(now_words, m.group(0)):
                st.end = d_end
            st.note(m.group(0), f"시작 {_label(y, mo)} 초")
        st.text.consume(*m.span())
    for m in st.text.finditer(rf"{YM}\s*까지"):
        y, mo = _ym(m, 1)
        if st.end is None and valid(mo, m.group(0)):
            st.end = _last_day(y, mo)
            st.note(m.group(0), f"종료 {_label(y, mo)} 말")
        st.text.consume(*m.span())
    for m in st.text.finditer(r"최근\s*(\d{1,2})\s*년(?:간|\s*동안)?"):
        if st.start is None:
            n = int(m.group(1))
            st.start = date(d_end.year - n, d_end.month, d_end.day) + timedelta(days=1)
            st.end = st.end or d_end
            st.note(m.group(0), f"최근 {n}년 ({st.start}~{st.end})")
        st.text.consume(*m.span())
    for m in st.text.finditer(rf"{now_words}\s*까지"):
        st.end = st.end or d_end
        st.text.consume(*m.span())
    for m in st.text.finditer(r"((?:19|20)\d{2})\s*년(?:\s*(?:한\s*해|동안|1년|에))?"):
        if st.start is None and st.end is None:
            y = int(m.group(1))
            st.start, st.end = date(y, 1, 1), date(y, 12, 31)
            st.note(m.group(0), f"기간 {y}년 한 해")
        st.text.consume(*m.span())


def _parse_capital(st: _State) -> None:
    pattern = (r"(?:초기\s*(?:자금|자본|금액)?|원금|투자\s*금(?:액)?|시드|자본금?)\s*(?:은|는|을|를|으로|로)?\s*"
               r"(\d[\d,]*(?:\.\d+)?)\s*(억|천만|백만|만|원)\s*원?")
    for m in st.text.finditer(pattern):
        st.initial_capital = _krw(m.group(1), m.group(2))
        st.note(m.group(0), f"초기 자금 {st.initial_capital:,.0f}원")
        st.text.consume(*m.span())


def _parse_filters(st: _State) -> None:
    fields = (("Marcap", r"시가\s*총액|시총"), ("Amount", r"거래\s*대금"))
    labels = {"Marcap": "시가총액", "Amount": "거래대금"}
    for name, word in fields:
        pct = rf"(?:{word})\s*(?:이|가|은|는)?\s*(상위|하위)\s*(\d+(?:\.\d+)?)\s*%\s*(?:만|이내|안|안에서|에서|중)?\s*(제외(?:하고)?|빼고|뺀|제외한)?"
        for m in st.text.finditer(pct):
            side, value, excl = m.group(1), _number(m.group(2)), m.group(3)
            if not 0 < value < 100:
                st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, m.group(0), "비율은 0%보다 크고 100%보다 작아야 합니다."))
            else:
                op = ("exclude_" if excl else "") + ("top_pct" if side == "상위" else "bottom_pct")
                st.filters.append({"field": name, "op": op, "value": value})
                verb = "제외" if excl else "만 대상"
                st.note(m.group(0), f"신호일 {labels[name]} {side} {value:g}% {verb}")
            st.text.consume(*m.span())
        absolute = (rf"(?:{word})\s*(?:이|가|은|는)?\s*(\d[\d,]*(?:\.\d+)?)\s*(조|천억|억|천만|백만|만)\s*원?\s*"
                    r"(이상|초과|이하|미만|넘는|보다\s*큰|보다\s*작은)")
        for m in st.text.finditer(absolute):
            krw = _krw(m.group(1), m.group(2))
            op = {"이상": "gte", "초과": "gt", "넘는": "gt", "이하": "lte", "미만": "lt"}.get(
                re.sub(r"\s", "", m.group(3)), "gt" if "큰" in m.group(3) else "lt")
            st.filters.append({"field": name, "op": op, "value": krw})
            st.note(m.group(0), f"신호일 {labels[name]} {op} {krw:,.0f}원")
            st.text.consume(*m.span())


def _add_factor(st: _State, phrase: str, term: str, direction_word: str | None) -> None:
    try:
        resolved = resolve_factor_alias(term, direction_word)
    except ValueError as exc:
        if "requires an explicit" in str(exc):
            st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, phrase,
                               f"'{term}'이(가) 높은 쪽과 낮은 쪽 중 어느 것이 좋은지 정해 주세요.",
                               [f"{term} 낮은", f"{term} 높은"]))
        else:
            st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, phrase, f"'{term}' 방향이 고정된 지표와 맞지 않습니다: {exc}"))
        return
    key = (resolved["source"], resolved["field"])
    for existing in st.factors:
        if (existing["source"], existing["field"]) == key:
            if existing["direction"] != resolved["direction"]:
                st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, phrase,
                                   f"같은 지표({resolved['field']})에 반대 방향이 함께 있습니다."))
            return
    st.factors.append({"name": resolved["field"], "source": resolved["source"], "field": resolved["field"],
                       "direction": resolved["direction"], "weight": 1.0, "transform": "identity"})
    better = "높을수록" if resolved["direction"] == "high" else "낮을수록"
    st.note(phrase, f"순위 기준 {resolved['source']}.{resolved['field']} ({better} 좋음)")


def _parse_factors(st: _State) -> None:
    for term, rx in ALIAS_TERMS:
        for m in st.text.finditer(rx):
            start, end = m.span()
            direction_word: str | None = None
            # Direction written right after: "PBR이 낮은", "시가총액 하위", "ROE 높을수록".
            after = re.compile(rf"(?:이|가|은|는|의)?\s*({LOW_WORDS}|{HIGH_WORDS})(?![가-힣A-Za-z])", re.IGNORECASE)
            ma = after.match(st.text.text, end)
            if ma and not any(st.text.used[ma.start():ma.end()]):
                direction_word = _direction_from(ma.group(1))
                if direction_word:
                    end = ma.end()
            if direction_word is None:
                # Direction written before: "낮은 PBR", "저PBR", "높은 분기 ROE".
                before = re.compile(rf"(?:^|(?<=[\s,(]))({LOW_WORDS}|{HIGH_WORDS})\s*$", re.IGNORECASE)
                mb = before.search(st.text.text, 0, start)
                if mb and not any(st.text.used[mb.start(1):start]):
                    direction_word = _direction_from(mb.group(1))
                    if direction_word:
                        start = mb.start(1)
            phrase = st.text.text[start:end]
            st.text.consume(start, end)
            _add_factor(st, phrase, term, direction_word)


def _parse_ambiguous(st: _State) -> None:
    direction = rf"(?:{LOW_WORDS}|{HIGH_WORDS})"
    for pattern, reason, options in AMBIGUOUS_RULES:
        wrapped = (rf"(?:(?<![가-힣A-Za-z]){direction}\s*)?(?:{pattern})"
                   rf"(?:(?:이|가|은|는)?\s*{direction}(?![가-힣A-Za-z]))?")
        for m in st.text.finditer(wrapped):
            st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, m.group(0), reason, list(options)))
            st.text.consume(*m.span())


def _parse_portfolio(st: _State) -> None:
    for m in st.text.finditer(r"(?:10|십)\s*분위|분위\s*(?:별|수|분석)?|decile"):
        st.deciles = True
        st.note(m.group(0), "전체 대상 종목을 점수 순으로 10개 묶음(D01~D10)으로 나눠 각각 계산")
        st.text.consume(*m.span())
    for m in st.text.finditer(r"(?:상위|하위|top)?\s*(\d{1,3})\s*(?:개\s*종목|종목|개(?!\s*월)|stocks?)"):
        n = int(m.group(1))
        if st.positions is not None and st.positions != n:
            st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, m.group(0), "보유 종목 수가 두 번 다르게 적혀 있습니다."))
        st.positions = n
        st.note(m.group(0), f"점수 상위 {n}종목 동일가중 보유")
        st.text.consume(*m.span())


def _parse_rebalance(st: _State) -> None:
    freq = (
        (r"매\s*월|매\s*달|월\s*별|월\s*간|한\s*달\s*마다|1\s*개월\s*마다|monthly", list(range(1, 13)), "매월"),
        (r"분기\s*(?:마다|별|에\s*한\s*번|1\s*회)?|3\s*개월\s*마다|quarterly", [3, 6, 9, 12], "분기마다(3·6·9·12월)"),
        (r"반기\s*(?:마다|별)?|반\s*년\s*마다|6\s*개월\s*마다", [6, 12], "반기마다(6·12월)"),
    )
    for pattern, months, label in freq:
        for m in st.text.finditer(pattern):
            if st.months is not None and st.months != months:
                st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, m.group(0), "리밸런싱 주기가 두 가지로 적혀 있습니다."))
            st.months = months
            st.note(m.group(0), f"리밸런싱 {label} 마지막 거래일 신호")
            st.text.consume(*m.span())
    month_list = r"(?<!\d)(\d{1,2}(?:\s*월?\s*(?:,|·|와|과|및|/|그리고)\s*\d{1,2})*)\s*월(?:\s*(?:에|마다|말))?"
    for m in st.text.finditer(month_list):
        months = sorted({int(x) for x in re.findall(r"\d{1,2}", m.group(1))})
        if not all(1 <= x <= 12 for x in months):
            st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, m.group(0), "월은 1~12 사이여야 합니다."))
        else:
            if st.months is not None and st.months != months:
                st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, m.group(0), "리밸런싱 달이 두 가지로 적혀 있습니다."))
            st.months = months
            st.note(m.group(0), "리밸런싱 " + "·".join(map(str, months)) + "월 마지막 거래일 신호")
        st.text.consume(*m.span())
    for m in st.text.finditer(r"(?:매\s*년|매\s*해|연\s*1\s*회|1\s*년\s*마다|연간|yearly|annual(?:ly)?)"):
        if st.months is None:
            st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, m.group(0), "1년에 한 번이면 몇 월에 할지 정해 주세요.",
                               ["4월", "12월"]))
        st.text.consume(*m.span())


def _parse_markets(st: _State) -> None:
    rules = ((r"코스피|KOSPI|유가\s*증권(?:\s*시장)?", "KOSPI"), (r"코스닥|KOSDAQ", "KOSDAQ"))
    for pattern, market in rules:
        for m in st.text.finditer(pattern):
            if market not in st.markets:
                st.markets.append(market)
            st.text.consume(*m.span())
    for m in st.text.finditer(r"국내\s*(?:주식|증시|상장)?|한국\s*(?:주식|증시)?|전\s*종목|전체\s*시장"):
        for market in ("KOSPI", "KOSDAQ"):
            if market not in st.markets:
                st.markets.append(market)
        st.text.consume(*m.span())


def _parse_costs(st: _State) -> None:
    for m in st.text.finditer(r"(?:거래\s*)?(?:비용|수수료)\s*(?:은|는|을|를)?\s*(?:없이|제외|빼고|0\s*%?\s*(?:으로|로)?|무시)"):
        st.gross_only = True
        st.note(m.group(0), "거래비용 0 (gross)만 계산")
        st.text.consume(*m.span())


def _parse_leftover(st: _State) -> None:
    for token in re.split(r"[\s,·.!?~()\[\]{}:;\"'“”‘’<>+*&|]+", st.text.leftover()):
        if token and not _is_filler(token):
            st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, token,
                               "이 표현은 등록된 조건과 맞지 않아 해석하지 않았습니다. 다른 말로 적거나 지원 조건을 골라 주세요."))


PARSERS: tuple[Callable[[_State], None], ...] = (
    _parse_benchmark, _parse_unsupported, _parse_period, _parse_capital, _parse_filters,
    _parse_factors, _parse_ambiguous, _parse_portfolio, _parse_rebalance, _parse_markets,
    _parse_costs, _parse_leftover,
)


def compile_request(text: str, *, data_end: date | None = None, root: Path = ROOT) -> dict[str, Any]:
    """Compile one Korean request into a validated Strategy DSL document or explicit gaps."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("request text must be a non-empty string")
    st = _State(text=_Text(text.strip()), data_end=data_end or latest_krx_session(root))
    for parser in PARSERS:
        parser(st)

    if not st.factors and not any(g.kind == STATUS_CAPABILITY_GAP for g in st.gaps):
        if not any(g.options for g in st.gaps):
            st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, "", "종목 순위를 매길 기준(팩터)이 없습니다.",
                               ["PBR 낮은", "12-1 모멘텀 높은", "시가총액 하위", "분기 ROE 높은"]))

    if not st.markets:
        st.markets = ["KOSPI", "KOSDAQ"]
        st.assumptions.append("시장을 적지 않아 코스피와 코스닥 전체를 대상으로 했습니다.")
    if st.deciles and st.positions is not None:
        st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, "", "10분위 분석과 상위 N종목 보유 중 하나만 고를 수 있습니다."))
    if not st.deciles and st.positions is None:
        st.positions = DEFAULT_POSITIONS
        st.assumptions.append(f"보유 종목 수를 적지 않아 점수 상위 {DEFAULT_POSITIONS}종목으로 했습니다.")
    has_dart = any(f["source"] == "dart" for f in st.factors)
    if st.months is None:
        if has_dart:
            st.months = sorted(DART_LEGACY_MONTHS)
            st.assumptions.append("리밸런싱 주기를 적지 않았고 재무 지표가 있어 4·10월(사업·반기보고서 반영)로 했습니다.")
        else:
            st.months = [3, 6, 9, 12]
            st.assumptions.append("리밸런싱 주기를 적지 않아 분기마다(3·6·9·12월)로 했습니다.")
    dart_policy = None
    if has_dart and not set(st.months) <= DART_LEGACY_MONTHS:
        dart_policy = "latest_disclosed_quarter"
        st.assumptions.append("재무 지표를 4·10월 외 달에 쓰므로 신호일까지 공시된 가장 최근 분기 재무를 씁니다.")

    if st.start is None and st.end is None:
        st.end = st.data_end
        st.start = date(st.end.year - DEFAULT_YEARS, st.end.month, st.end.day) + timedelta(days=1)
        st.assumptions.append(f"기간을 적지 않아 최근 {DEFAULT_YEARS}년({st.start}~{st.end})으로 했습니다.")
    elif st.start is None:
        st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, "", "끝나는 해만 있습니다. 시작 시점을 정해 주세요."))
    elif st.end is None:
        st.end = st.data_end
        st.assumptions.append(f"끝나는 시점을 적지 않아 자료 마지막 거래일 {st.data_end}까지로 했습니다.")
    if st.end is not None and st.end > st.data_end:
        st.assumptions.append(f"요청 종료일 {st.end}이 자료 마지막 거래일 {st.data_end} 이후라 {st.data_end}까지 계산합니다.")
        st.end = st.data_end
    if st.start is not None and st.end is not None and st.start > st.end:
        st.gaps.append(Gap(STATUS_NEEDS_CLARIFICATION, "", f"시작일 {st.start}이 종료일 {st.end}보다 늦습니다."))

    if st.initial_capital is None:
        st.initial_capital = DEFAULT_INITIAL_CAPITAL
        st.assumptions.append("초기 자금을 적지 않아 1,000만원으로 했습니다.")
    if st.gross_only:
        costs = {"gross": {}}
    else:
        costs = {"base": dict(DEFAULT_COSTS)}
        st.assumptions.append("거래비용은 기본값(수수료 1.5bp, 매도세 15bp, 스프레드 3bp, 슬리피지 5bp)을 넣었습니다.")

    gaps = [g.to_dict() for g in st.gaps]
    if any(g.kind == STATUS_CAPABILITY_GAP for g in st.gaps):
        status = STATUS_CAPABILITY_GAP
    elif st.gaps:
        status = STATUS_NEEDS_CLARIFICATION
    else:
        status = STATUS_OK

    result: dict[str, Any] = {
        "compiler": "strategy_nl_compiler",
        "compiler_version": COMPILER_VERSION,
        "status": status,
        "request": text,
        "interpretation": st.interpretation,
        "assumptions": st.assumptions,
        "gaps": gaps,
        "strategy": None,
        "strategy_fingerprint": None,
    }
    if status != STATUS_OK:
        return result

    digest = hashlib.sha256(unicodedata.normalize("NFKC", text.strip()).encode("utf-8")).hexdigest()[:12]
    rebalance: dict[str, Any] = {"frequency": "months", "months": st.months, "trading_day": "last"}
    if dart_policy:
        rebalance["dart_period_policy"] = dart_policy
    portfolio: dict[str, Any] = {"weighting": "equal"}
    if st.deciles:
        portfolio.update({"selection": "deciles", "number_of_positions": None})
    else:
        portfolio["number_of_positions"] = st.positions
    title = re.sub(r"\s+", " ", text.strip())
    strategy: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "strategy_id": f"nl-{digest}",
        "title": title[:80],
        "asset_class": "kr_equity",
        "universe": {"markets": st.markets, "require_tradable_on_signal": True, "filters": st.filters},
        "factors": st.factors,
        "portfolio": portfolio,
        "rebalance": rebalance,
        "execution": {"lag_sessions": 1, "price": "next_close"},
        "cost_scenarios": costs,
        "period": {
            "start": st.start.isoformat(), "end": st.end.isoformat(),
            "book_start": st.start.isoformat(), "book_end": st.end.isoformat(),
            "as_of_date": st.end.isoformat(),
        },
        "initial_capital": st.initial_capital,
        "metadata": {
            "natural_language_request": unicodedata.normalize("NFKC", text.strip()),
            "compiler": "strategy_nl_compiler",
            "compiler_version": COMPILER_VERSION,
            "assumptions": list(st.assumptions),
        },
    }
    if st.benchmark:
        strategy["benchmark"] = {"source": "index", "symbol": st.benchmark}
    spec = StrategySpec.from_dict(strategy)  # strict schema + registry constraints; raises on compiler bugs
    result["strategy"] = strategy
    result["strategy_fingerprint"] = spec.fingerprint()
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Compile a Korean natural-language request into Strategy DSL JSON")
    ap.add_argument("request", help="자연어 전략 요청 (따옴표로 감싸기)")
    ap.add_argument("--write", help="status=ok일 때 Strategy DSL JSON을 저장할 새 파일 경로")
    ap.add_argument("--data-end", help="상대 기간 계산 기준일 YYYY-MM-DD (기본: 저장소 KRX 마지막 거래일)")
    args = ap.parse_args(argv)
    data_end = date.fromisoformat(args.data_end) if args.data_end else None
    result = compile_request(args.request, data_end=data_end)
    if args.write and result["status"] == STATUS_OK:
        out = Path(args.write)
        if out.exists():
            raise SystemExit(f"refusing to overwrite existing file: {out}")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result["strategy"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        result["written_to"] = out.as_posix()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return EXIT_CODES[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
