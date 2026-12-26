"""Reviewed CNY snapshot. No network lookup. Rates are microyuan per million tokens."""
import json
import time
from types import MappingProxyType
from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))
SOURCE = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"
VERSION = "DS_CNY_20261218_1"
CHECKED = datetime(2026,12,18,8,37,58,tzinfo=BEIJING)
START = int(CHECKED.timestamp())
END = START + 30*86400
# Both reviews confirmed the same rates. Keep the old revision immutable.
RATES = MappingProxyType({
    "deepseek-flash": ("DeepSeek-V4.1-Flash-1214",20_000,1_000_000,4_000_000),
    "deepseek-v4-pro": ("DeepSeek-V4-Pro-0813",150_000,4_500_000,13_500_000),
})


def _dec16(model):
    revision,hit,miss,output = RATES[model]
    return dict(provider="deepseek",model=model,revision=revision,currency="CNY",
                version="DS_CNY_20261216_1",source=SOURCE,checked="2026-12-16",
                effective=int(datetime(2026,12,16,tzinfo=BEIJING).timestamp()),
                expires=int(datetime(2026,12,23,tzinfo=BEIJING).timestamp()),
                zone="UTC+08:00",holidays=[],peak_minutes=[[540,720],[840,1080]],
                idle=dict(input_hit=hit,input_miss=miss,output=output),
                peak=dict(input_hit=2*hit,input_miss=2*miss,output=2*output))


# Freeze each reviewed revision independently of the active pointer. Add a new
# row on renewal; never edit or regenerate a retired revision from new rates.
ARCHIVE = MappingProxyType({
    **{("DS_CNY_20261216_1",m):json.dumps(_dec16(m)) for m in RATES},
    **{("DS_CNY_20261218_1",m):json.dumps(dict(_dec16(m),version="DS_CNY_20261218_1",
        checked=CHECKED.isoformat(),effective=START,expires=END,holidays=["2027-01-01"])) for m in RATES},
})


def snapshot(model,version=None):
    try:
        return json.loads(ARCHIVE[VERSION if version is None else version,model])
    except KeyError:
        raise ValueError("Unknown price revision") from None


def reviewed(price):
    return (type(price.get("version")) is str and type(price.get("model")) is str
            and (price["version"],price["model"]) in ARCHIVE)


def current(price,now):
    return (reviewed(price) and price["version"]==VERSION
            and price["effective"]<=now<price["expires"])


def price_for(provider,model,deadline):
    if provider=="deepseek":
        price = snapshot(model)
        if not current(price,time.time()):
            raise ValueError("DeepSeek price snapshot outside its validity window")
        return price
    if provider!="openai":
        raise ValueError("Unknown provider")
    return dict(provider=provider,model=model,version="TEST_ONLY_v1",currency="USD",
                input_miss=1_000_000,output=2_000_000,expires=deadline)


def band(price,start,end):
    """Peak if any part of the closed observation interval could be peak."""
    if not price["effective"] <= start <= end < price["expires"]:
        return "peak"
    first,last = (datetime.fromtimestamp(v,BEIJING) for v in (start,end))
    day = first.replace(hour=0,minute=0,second=0,microsecond=0)
    while day <= last:
        if day.weekday()<5 and day.date().isoformat() not in price["holidays"]:
            for lo,hi in price["peak_minutes"]:
                if first < day+timedelta(minutes=hi) and last >= day+timedelta(minutes=lo):
                    return "peak"
        day += timedelta(days=1)
    return "idle"


def charge(price,inputs,outputs,*,hit=0,period="peak"):
    """Reservations always use the peak miss rate and full completion limit."""
    if type(hit) is not int or not 0 <= hit <= inputs:
        raise ValueError("Invalid cache split")
    if reviewed(price):
        rates = price[period]
        amount = (inputs-hit)*rates["input_miss"] + hit*rates["input_hit"] + outputs*rates["output"]
    else:
        amount = inputs*price["input_miss"] + outputs*price["output"]
    return [1,inputs+outputs,(amount+999_999)//1_000_000]
