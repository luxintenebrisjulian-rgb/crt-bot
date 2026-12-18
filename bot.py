"""CRT sinyal botu: forex, emtia ve kripto paritelerini tarar, kurulum oluşunca Telegram'a grafikli mesaj atar.
Sadece bilgi verir, hiçbir yerde işlem açmaz. Şifreler kodda değil, GitHub Secrets'ta durur."""
import io, json, os, sys, time
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

# ---------------- AYARLAR ----------------
BOT_ADI = "CRTist Sinyal"
# ad: (canlı kaynak kodu, geçmiş kaynak kodu, tahmini gidiş dönüş masraf oranı)
SEMBOLLER = {
    "XAUUSD": ("XAUUSD", "GC=F", 0.00012),
    "XAGUSD": ("XAGUSD", "SI=F", 0.0006),
    "BRENT":  ("UKOIL",  "BZ=F", 0.0005),
    "EURUSD": ("EURUSD", "EURUSD=X", 0.0001),
    "GBPUSD": ("GBPUSD", "GBPUSD=X", 0.00012),
    "USDJPY": ("USDJPY", "USDJPY=X", 0.0001),
    "USDCAD": ("USDCAD", "USDCAD=X", 0.00012),
    "AUDUSD": ("AUDUSD", "AUDUSD=X", 0.00012),
    "AUDCAD": ("AUDCAD", "AUDCAD=X", 0.0002),
    "EURGBP": ("EURGBP", "EURGBP=X", 0.0002),
}
# Kripto: OKX vadeli (perpetual) fiyatları. BTC ve ETH hep taranır, diğerleri yalnız kırılım varken.
KRIPTO_SABIT = ["BTC", "ETH"]
KRIPTO_ADAY = ["SOL", "XRP", "BNB", "DOGE", "ADA", "TRX", "LINK", "AVAX", "SUI", "LTC", "DOT", "BCH"]
KIRILIM_GUN = 20             # günlük kapanış son 20 günün tepesini ya da dibini aşarsa kırılım
KIRILIM_OMUR = 5             # kırılımdan sonra kaç gün taransın
KRIPTO_MASRAF = 0.0011       # gidiş dönüş komisyon + spread
for _k in KRIPTO_SABIT + KRIPTO_ADAY:
    SEMBOLLER[_k + "USDT"] = (_k + "-USDT-SWAP", None, KRIPTO_MASRAF)
# giriş grafiği (dk): (giriş adı, CRT mumu, CRT adı, bias mumu, en geç kaç dk sonra mesaj atılır)
ZAMAN = {
    5:    ("5 dakika",  "1h", "1 saatlik", "D", 40),
    15:   ("15 dakika", "4h", "4 saatlik", "W", 60),
    60:   ("1 saat",    "D",  "Günlük",    "M", 120),
    240:  ("4 saat",    "W",  "Haftalık",  "Y", 240),
    1440: ("günlük",    "M",  "Aylık",     "Y", 600),
}
KEYLEVEL_SART = True         # fiyat key level'a değmeden sinyal yok
# giriş grafiği: (FVG ve order block aranan mumlar, eski dip/tepe aranan dönemler)
KEYLEVEL = {
    5:    (("1h", "4h"), ("D", "W")),
    15:   (("4h", "D"), ("D", "W")),
    60:   (("4h", "D", "W"), ("W", "M")),
    240:  (("D", "W"), ("M",)),
    1440: (("W", "M"), ("Y",)),
}
BIAS_FILTRESI = {5, 15, 60}  # bias'a ters kurulumları bu giriş grafiklerinde ele
EN_COK_MASRAF = 0.05         # masraf riskin %5'ini aşarsa sinyal yok
KACAN = 0.3                  # fiyat girişten riskin %30'u kadar uzaklaştıysa sinyal atma
DURUM = "durum.json"
ONBELLEK = "onbellek"        # geçmiş mumlar (6 saatte bir yenilenir)
# -----------------------------------------

UTC, NY, TR = timezone.utc, ZoneInfo("America/New_York"), ZoneInfo("Europe/Istanbul")
AD = {k: f"{v[2]} CRT · giriş {v[0]}" for k, v in ZAMAN.items()}


@dataclass
class Mum:
    t: datetime   # açılış (UTC)
    o: float
    h: float
    l: float
    c: float


# ---------- zaman dilimleri ----------
SERI = 2         # CISD için en az kaç mumluk seri gerekir (geçmiş testi 1'i de dener)
GUN = "forex"    # şu an işlenen paritenin gün düzeni


def kripto(ad):
    return SEMBOLLER[ad][1] is None


def piyasa(ad):
    global GUN
    GUN = "kripto" if kripto(ad) else "forex"


def yerel(t):
    return _yerel(t, GUN)


def kova(t, kod):
    return _kova(t, kod, GUN)


@lru_cache(None)
def _yerel(t, gun):
    """Forex günü New York 17:00'de, kripto günü UTC 00:00'da başlar; saati buna göre kaydırır."""
    if gun == "kripto":
        return t.astimezone(UTC).replace(tzinfo=None)
    return t.astimezone(NY).replace(tzinfo=None) + timedelta(hours=7)


@lru_cache(None)
def _kova(t, kod, gun):
    y = _yerel(t, gun)
    g = y.date()
    if kod == "15": return g, y.hour, y.minute // 15
    if kod == "1h": return g, y.hour
    if kod == "4h": return g, y.hour // 4
    return {"D": g, "W": g - timedelta(days=g.weekday()), "M": (g.year, g.month), "Y": g.year}[kod]


def birlestir(ham, dk, taban):
    """Küçük mumlardan büyük mum yapar; kapanmamış son mumu atar."""
    if dk == taban:
        return list(ham)
    kod = KOD[dk]
    out, son = [], None
    for m in ham:
        k = kova(m.t, kod)
        if k != son:
            out.append(Mum(m.t, m.o, m.h, m.l, m.c)); son = k
        else:
            z = out[-1]
            z.h, z.l, z.c = max(z.h, m.h), min(z.l, m.l), m.c
    if out and kova(ham[-1].t + timedelta(minutes=taban), kod) == son:
        out.pop()
    return out


def bitis(ham, t, dk, taban):
    """t'de açılan mumun gerçek kapanış zamanı."""
    if dk == taban:
        return t + timedelta(minutes=dk)
    kod = KOD[dk]
    k, i = kova(t, kod), bisect_left(ham, t, key=lambda m: m.t)
    while i < len(ham) and kova(ham[i].t, kod) == k:
        i += 1
    return ham[i - 1].t + timedelta(minutes=taban)


KOD = {15: "15", 60: "1h", 240: "4h", 1440: "D"}


# ---------- CRT kuralları (CRTist ile aynı mantık) ----------
def sinyaller(b, dk, masraf):
    """Geçmişteki bütün girişleri döndürür. Yalnız kapanmış mum kullanır."""
    ust, bias_k = ZAMAN[dk][1], ZAMAN[dk][3]
    out, bekleyen = [], []
    nD = nU = 0
    lD = rD = lU = rU = None
    bh = bl = bc = ch = cl = None
    bias = 0
    z = q = None
    for i, m in enumerate(b):
        # CISD seviyesi: en az SERI mumluk son serinin ilk açılışı
        if m.c < m.o:
            nD, nU = nD + 1, 0
            if nD == 1: lD = m.o
            if nD == SERI: rD = lD
        elif m.c > m.o:
            nU, nD = nU + 1, 0
            if nU == 1: lU = m.o
            if nU == SERI: rU = lU
        # bias: bir üst modelin yönü
        if i == 0 or kova(m.t, bias_k) != kova(b[i - 1].t, bias_k):
            if ch is not None:
                su = bl < cl and bc > cl and bh <= ch
                sd = bh > ch and bc < ch and bl >= cl
                bias = 1 if bc > ch or su else -1 if bc < cl or sd else bias
            ch, cl, bh, bl = bh, bl, m.h, m.l
        else:
            bh, bl = max(bh, m.h), min(bl, m.l)
        bc = m.c
        # üst zaman mumu
        if z is None or kova(m.t, ust) != kova(b[i - 1].t, ust):
            for t in bekleyen:
                t["yas"] += 1
                if t["yas"] == 1 and ((z["h"] > t["hi"] and z["l"] < t["lo"]) or z["c"] <= t["lo"] or z["c"] >= t["hi"]):
                    t["bitti"] = True
            q, z = z, dict(h=m.h, l=m.l, c=m.c, iH=i, iL=i, i0=i, kH=rU, kL=rD, xH=False, xL=False, uU=False, uD=False)
        else:
            if m.h > z["h"]: z.update(h=m.h, iH=i, kH=rU, xH=False)
            if m.l < z["l"]: z.update(l=m.l, iL=i, kL=rD, xL=False)
            z["c"] = m.c
        if z["kH"] is not None and m.c < z["kH"]: z["xH"] = True
        if z["kL"] is not None and m.c > z["kL"]: z["xL"] = True
        if q is None:
            continue
        ic = q["l"] < m.c < q["h"]
        if ic and z["l"] < q["l"] and z["h"] <= q["h"] and not z["uU"] and z["kL"] is not None:
            z["uU"] = True
            bekleyen.append(dict(d=1, hi=q["h"], lo=q["l"], c1=q, c2=b[z["i0"]].t, yas=0, bitti=dk in BIAS_FILTRESI and bias == -1, i1=q["iL"]))
        if ic and z["h"] > q["h"] and z["l"] >= q["l"] and not z["uD"] and z["kH"] is not None:
            z["uD"] = True
            bekleyen.append(dict(d=-1, hi=q["h"], lo=q["l"], c1=q, c2=b[z["i0"]].t, yas=0, bitti=dk in BIAS_FILTRESI and bias == 1, i1=q["iH"]))
        for t in bekleyen:
            if t["bitti"]:
                continue
            up = t["d"] == 1
            if t["yas"] == 0:
                t["x"], t["ix"], t["lvl"], t["bk"] = (z["l"], z["iL"], z["kL"], z["xL"]) if up else (z["h"], z["iH"], z["kH"], z["xH"])
            else:
                if (m.l < t["x"]) if up else (m.h > t["x"]):
                    t["bitti"] = True
                    continue
                t["bk"] = t["bk"] or ((m.c > t["lvl"]) if up else (m.c < t["lvl"]))
            if t["yas"] > 2:
                t["bitti"] = True
                continue
            if t["bk"] and t["lo"] < m.c < t["hi"]:
                t["bitti"] = True
                op = t["hi"] if up else t["lo"]
                risk = abs(m.c - t["x"])
                orta = (t["hi"] + t["lo"]) / 2
                if risk <= 0 or masraf * m.c > EN_COK_MASRAF * risk:
                    continue
                out.append(dict(d=t["d"], i=i, ix=t["ix"], i1=t["i1"], t=m.t, giris=m.c, stop=t["x"],
                                tp=[orta, op] if t["d"] * (orta - m.c) > .2 * risk else [op],
                                hi=t["hi"], lo=t["lo"], bias=bias,
                                c1t=b[t["c1"]["i0"]].t, c2t=t["c2"]))
        bekleyen = [t for t in bekleyen if not t["bitti"]]
    return out


MUM_ADI = {"1h": "1 saatlik", "4h": "4 saatlik", "D": "günlük", "W": "haftalık", "M": "aylık"}
DONEM_ADI = {"D": "önceki gün", "W": "önceki hafta", "M": "önceki ay", "Y": "önceki yıl"}


class Harita:
    """Bir paritenin üst zaman mumları. Key level yalnız CRT'den önce kapanmış mumlardan okunur."""
    def __init__(self, b60):
        self.m = {"1h": b60}
        for kod in ("4h", "D", "W", "M", "Y"):
            out, son = [], None
            for x in b60:
                k = kova(x.t, kod)
                if k != son:
                    out.append(Mum(x.t, x.o, x.h, x.l, x.c)); son = k
                else:
                    z = out[-1]
                    z.h, z.l, z.c = max(z.h, x.h), min(z.l, x.l), x.c
            self.m[kod] = out

    def once(self, kod, t):
        """t'den önce kapanmış kod mumlarının sayısı."""
        l = self.m[kod]
        i = bisect_left(l, t, key=lambda m: m.t)
        # t, son mumun içindeyse o mum daha kapanmamıştır
        return i - 1 if i and kova(l[i - 1].t, kod) == kova(t, kod) else i

    def bul(self, s, dk):
        """Süpürmenin değdiği key level'lar: [(ad, alt, üst)]"""
        d, uc, crt = s["d"], s["stop"], ZAMAN[dk][1]
        yon = lambda p: d * p                              # satışı alış gibi düşün
        c1uc = s["lo"] if d == 1 else s["hi"]
        bul = []
        crtm, son = self.m[crt], self.once(crt, s["c1t"])
        mumlar, donem = KEYLEVEL[dk]
        dip = lambda m: yon(m.l if d == 1 else m.h)        # yöne göre dip ve tepe
        tepe = lambda m: yon(m.h if d == 1 else m.l)
        for kod in reversed(donem):
            n = self.once(kod, s["c2t"])
            if not n:
                continue
            sev = dip(self.m[kod][n - 1])
            bas = self.m[kod][n].t if n < len(self.m[kod]) else s["c2t"]
            i = bisect_left(self.m["1h"], bas, key=lambda m: m.t)
            j = bisect_left(self.m["1h"], s["c1t"], key=lambda m: m.t)
            if yon(uc) < sev < yon(s["giris"]) and all(dip(m) >= sev for m in self.m["1h"][i:j]):
                bul.append((f"{DONEM_ADI[kod]} {'dibi' if d == 1 else 'tepesi'}", yon(sev), yon(sev)))
        for kod in reversed(mumlar):
            l, n = self.m[kod], self.once(kod, s["c1t"])
            for k in range(n - 1, max(1, n - 60), -1):
                alt, ust = tepe(l[k - 2]), dip(l[k])
                if ust <= alt:
                    continue                               # boşluk yok
                bolge = [("FVG", alt, ust)]
                for q in range(k - 2, max(-1, k - 5), -1):
                    if yon(l[q].c) < yon(l[q].o):          # hareketten önceki son ters mum
                        bolge.append(("order block", dip(l[q]), yon(l[q].o)))
                        break
                # oluştuktan sonra yarısına kadar dolduysa artık geçersiz
                p = bisect_left(crtm, l[k].t, key=lambda m: m.t)
                while p < son and kova(crtm[p].t, kod) == kova(l[k].t, kod):
                    p += 1
                for ad, x, y in bolge:
                    if yon(uc) <= y and max(yon(uc), yon(c1uc)) >= x and yon(s["giris"]) > x and \
                       all(dip(m) > (x + y) / 2 for m in crtm[p:son]):
                        bul.append((f"{MUM_ADI[kod]} {ad}", min(yon(x), yon(y)), max(yon(x), yon(y))))
                if len(bul) >= 3:
                    break
        tek = {}
        for x in bul:
            tek.setdefault(x[0], x)
        return list(tek.values())[:2]


def kat(s, hedef):
    return abs(hedef - s["giris"]) / abs(s["giris"] - s["stop"])


def izle(tr, mumlar, masraf, taban):
    """Açık sinyali yeni mumlarla ilerletir, olan biteni döndürür. Aynı mumda ikisi birden varsa stop sayılır.
    Sonuç, her hedefte eşit parça kapatılmış gibi hesaplanır."""
    olay, n, up = [], len(tr["tp"]), tr["d"] == 1
    bas = datetime.fromisoformat(tr["izlenen"])
    mr = masraf * tr["giris"] / abs(tr["giris"] - tr["stop"])
    for m in mumlar[bisect_left(mumlar, bas, key=lambda q: q.t):]:
        tr["izlenen"] = (m.t + timedelta(minutes=taban)).isoformat()
        if (m.l <= tr["stop"]) if up else (m.h >= tr["stop"]):
            tr["durum"] = "stop"
            tr["R"] = (sum(kat(tr, p) for p in tr["tp"][:tr["hit"]]) - (n - tr["hit"])) / n - mr
            olay.append("stop")
            break
        hn = sum(1 for p in tr["tp"] if tr["d"] * ((m.h if up else m.l) - p) >= 0)
        if hn > tr["hit"]:
            tr["hit"] = hn
            olay.append(f"tp{hn}")
            if hn == n:
                tr["durum"] = "tamam"
                tr["R"] = sum(kat(tr, p) for p in tr["tp"]) / n - mr
                break
    return olay


# ---------- görsel ----------
def fy(p):
    return f"{p:,.2f}" if p >= 1000 else f"{p:.3f}" if p >= 20 else f"{p:.5f}" if p >= .5 else f"{p:.6f}"


def gorsel(b, s, ad, dk, sonuc=None):
    """sonuc verilirse girişten sonraki mumlar da çizilir (kapanış görseli)."""
    import matplotlib
    matplotlib.use("Agg")
    matplotlib.rcParams["font.family"] = "DejaVu Sans"
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle
    e = s["i"]
    bas = max(0, min(s["i1"] - 8, e - 70))
    bas = max(bas, e - 170)
    v = b[bas:] if sonuc else b[bas:e + 1]
    n = len(v)
    sag = max(14, int(n * .28))
    KY, KK, YZ = "#1F8A70", "#D1495B", "#1B2430"
    fig = plt.figure(figsize=(16, 9), dpi=100, facecolor="#F5F2EB")
    ax = fig.add_axes([.025, .075, .955, .80], facecolor="#F5F2EB")
    for k, m in enumerate(v):
        r = KY if m.c >= m.o else YZ
        ax.plot([k, k], [m.l, m.h], color=r, lw=1.3, zorder=3)
        ax.add_patch(Rectangle((k - .34, min(m.o, m.c)), .68, max(abs(m.c - m.o), (m.h - m.l) * .01 + 1e-9), color=r, zorder=4, lw=0))
    x0 = e - bas + .6
    x1 = max(n + 1, x0 + sag * .55)
    sag2 = x1 / .77          # sağdaki yazılara sabit yer
    for a, c, r in ((s["giris"], s["stop"], KK), (s["giris"], s["tp"][-1], KY)):
        ax.add_patch(Rectangle((x0, min(a, c)), x1 - x0, abs(a - c), color=r, alpha=.20, lw=0, zorder=1))
    ys = [s["stop"], s["giris"], *s["tp"]]
    lo, hi = min([m.l for m in v] + ys), max([m.h for m in v] + ys)
    pay = (hi - lo) * .07
    # süpürülen aralık (C1)
    c1 = max(0, s["i1"] - bas)
    for y in (s["hi"], s["lo"]):
        ax.plot([c1, x0], [y, y], color="#8A8577", lw=1.1, ls=(0, (5, 4)), zorder=2)
    yan = s["lo"] if s["d"] == 1 else s["hi"]
    ax.annotate("süpürme", (s["ix"] - bas, s["stop"]), xytext=(0, -20 if s["d"] == 1 else 14), textcoords="offset points",
                ha="center", fontsize=12, color="#6A6558")
    for _, alt, ust in s.get("kl", [])[:1]:
        ince = (hi - lo) * .004
        ax.add_patch(Rectangle((c1, alt - ince), x0 - c1, ust - alt + 2 * ince, color="#D9A441", alpha=.30, lw=0, zorder=1))
    et = [("Zarar Durdur", s["stop"], KK), ("Giriş", s["giris"], YZ)] + \
         [(f"Kâr Al-{k+1}  {kat(s, p):.2f}R", p, KY) for k, p in enumerate(s["tp"])]
    et.sort(key=lambda q: q[1])
    en_az, son, ky = (hi - lo + 2 * pay) * .042, -1e18, []
    for _, p, _ in et:          # etiketler üst üste binmesin
        son = max(p, son + en_az); ky.append(son)
    fark = sum(a - q[1] for a, q in zip(ky, et)) / len(et)
    for (yazi, p, r), y in zip(et, ky):
        y -= fark
        ax.plot([x0, x1], [p, p], color=r, lw=1.6, zorder=5)
        ax.plot([x1, x1 + sag * .03], [p, y], color=r, lw=1, zorder=5)
        ax.text(x1 + sag * .045, y, f"{yazi}   {fy(p)}", va="center", fontsize=13, color=r, fontweight="bold")
    ax.set_xlim(-1, sag2); ax.set_ylim(lo - pay, hi + pay)
    tik = list(range(0, n, max(1, n // 7)))
    ax.set_xticks(tik, [v[k].t.astimezone(TR).strftime("%d.%m %H:%M") for k in tik], fontsize=11, color="#6A6558")
    ax.set_yticks([]); ax.tick_params(length=0)
    for sp in ax.spines.values(): sp.set_visible(False)
    if sonuc:
        ax.plot([n - 1], [v[-1].c], "o", ms=9, color=YZ, zorder=6)
    yon, yr = ("ALIŞ", KY) if s["d"] == 1 else ("SATIŞ", KK)
    ciz = fig.canvas.get_renderer()
    sagi = lambda y: y.get_window_extent(ciz).x1 / fig.bbox.width
    y1 = fig.text(.03, .925, ad, fontsize=25, fontweight="bold", color=YZ)
    y2 = fig.text(sagi(y1) + .02, .928, yon, fontsize=18, fontweight="bold", color="white",
                  bbox=dict(boxstyle="round,pad=.35", fc=yr, ec="none"))
    kap = (s["t"] + timedelta(minutes=dk)).astimezone(TR)
    if sonuc:
        fig.text(sagi(y2) + .025, .928, sonuc, fontsize=19, fontweight="bold",
                 color=KY if "+" in sonuc else KK)
        kap = (v[-1].t + timedelta(minutes=dk)).astimezone(TR)
    if s.get("kl"):
        fig.text(.03, .018, "Key level (sarı): " + s["kl"][0][0], fontsize=14, color="#8A6414", fontweight="bold")
    fig.text(.975, .93, f"{BOT_ADI}  ·  {AD[dk]}  ·  {kap:%d.%m.%Y %H:%M}", fontsize=14, color="#6A6558", ha="right")
    buf = io.BytesIO(); fig.savefig(buf, format="png"); plt.close(fig)
    return buf.getvalue()


def kapanis_gorseli(ham, tr, taban):
    """Kapanan işlemin girişten kapanışa kadarki grafiği."""
    bit = datetime.fromisoformat(tr["izlenen"])
    b = []
    for m in ham[:bisect_left(ham, bit, key=lambda q: q.t)]:
        if tr["dk"] != taban and b and kova(b[-1].t, KOD[tr["dk"]]) == kova(m.t, KOD[tr["dk"]]):
            z = b[-1]; z.h, z.l, z.c = max(z.h, m.h), min(z.l, m.l), m.c
        else:
            b.append(Mum(m.t, m.o, m.h, m.l, m.c))
    yer = {m.t.isoformat(): i for i, m in enumerate(b)}
    if any(tr[k] not in yer for k in ("t", "tx", "t1")):
        return None                      # çok eski işlem, mumları artık elde yok
    s = dict(tr, i=yer[tr["t"]], ix=yer[tr["tx"]], i1=yer[tr["t1"]], t=b[yer[tr["t"]]].t)
    return gorsel(b, s, tr["ad"], tr["dk"], f"{tr['R']:+.2f}R")


def mesaj(s, ad, dk):
    sat = [f"{'🟢 ALIŞ' if s['d'] == 1 else '🔴 SATIŞ'} SİNYALİ | #{ad}", f"⏱ {AD[dk]}", "",
           f"🔰 Giriş Seviyesi: {fy(s['giris'])}"]
    sat += [f"🎯 Kâr Al-{k+1}: {fy(p)}  ({kat(s, p):.2f}R)" for k, p in enumerate(s["tp"])]
    sat += [f"⛔️ Zarar Durdur: {fy(s['stop'])}",
            f"🗝 Key level: {' + '.join(x[0] for x in s['kl']) if s.get('kl') else 'yok'}",
            f"🧭 Bias: {'yukarı' if s['bias'] == 1 else 'aşağı' if s['bias'] == -1 else 'belirsiz'}", ""]
    sat.append("Yatırım tavsiyesi değildir.")
    return "\n".join(sat)


# ---------- dış dünya ----------
def api(metot, dosya=None, **veri):
    import requests
    tok = os.environ["TELEGRAM_TOKEN"].strip()
    try:
        r = requests.post(f"https://api.telegram.org/bot{tok}/{metot}", data=veri, files=dosya, timeout=40).json()
    except Exception as e:      # hata metninde token görünmesin
        raise RuntimeError(f"Telegram'a ulaşılamadı ({type(e).__name__})") from None
    if not r.get("ok"):
        raise RuntimeError(f"Telegram reddetti: {r.get('description')}")
    return r["result"]


def gonder(metin, png=None, yanit=None):
    v = dict(chat_id=os.environ["TELEGRAM_CHAT_ID"].strip())
    if yanit:
        v["reply_parameters"] = json.dumps(dict(message_id=yanit, allow_sending_without_reply=True))
    if png:
        return api("sendPhoto", dosya={"photo": ("crt.png", png)}, caption=metin, **v)["message_id"]
    return api("sendMessage", text=metin, **v)["message_id"]


def indir(url, **p):
    import requests
    ne = ""
    for deneme in range(3):
        try:
            c = requests.get(url, params=p, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
            if c.status_code == 200:
                return c.json()
            ne = f"kod {c.status_code}"
        except (requests.RequestException, ValueError) as e:
            ne = type(e).__name__
        time.sleep(2 * (deneme + 1))
    raise RuntimeError(f"kaynak yanıt vermedi ({ne})")


def temiz(satir):
    """(saniye, o, h, l, c) satırlarını muma çevirir, hafta sonunu atar."""
    out = []
    for t, o, h, l, c in satir:
        z = datetime.fromtimestamp(t, UTC)
        if GUN == "kripto" or yerel(z).weekday() < 5:
            out.append(Mum(z, o, max(o, h, l, c), min(o, h, l, c), c))
    return out


def coz_gecmis(j, taban):
    r = j["chart"]["result"][0]
    veri_ani, q = r["meta"]["regularMarketTime"], r["indicators"]["quote"][0]
    return [x for x in zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"])
            if None not in x and x[0] % (taban * 60) == 0 and x[0] + taban * 60 <= veri_ani]


def coz_canli(j):
    out = [(int(datetime.fromisoformat(x["openTime"].replace("Z", "+00:00")).timestamp()),
            *(float(x[k]) for k in ("open", "high", "low", "close"))) for x in j["bars"] if not x["isOpen"]]
    return sorted(out)


def ekle(eski, yeni):
    """Geçmişi canlı mumlarla birleştirir. Vadeli fiyat farkını ortak mumlardan ölçüp geçmişi kaydırır."""
    e, y = {x[0]: x for x in eski}, {x[0]: x for x in yeni}
    ortak = sorted(y[t][4] - e[t][4] for t in e.keys() & y.keys())
    if len(ortak) < 12:
        raise RuntimeError("geçmiş ile canlı veri örtüşmüyor")
    fark = ortak[len(ortak) // 2]
    ilk = min(y)
    out = [(t, *(p + fark for p in x[1:])) for t, x in e.items() if t < ilk] + list(y.values())
    # canlı kaynakta eksik mum varsa geçmişten tamamla
    out += [(t, *(p + fark for p in x[1:])) for t, x in e.items() if t >= ilk and t not in y]
    return sorted(out)


def gecmis_mum(ad, taban):
    yol = os.path.join(ONBELLEK, f"{ad}_{taban}.json")
    if os.path.exists(yol):
        with open(yol) as f:
            k = json.load(f)
        if time.time() - k["an"] < 6 * 3600:
            return k["mum"]
    m = coz_gecmis(indir(f"https://query1.finance.yahoo.com/v8/finance/chart/{SEMBOLLER[ad][1]}",
                         interval="5m" if taban == 5 else "1h", range="60d" if taban == 5 else "730d"), taban)
    os.makedirs(ONBELLEK, exist_ok=True)
    with open(yol, "w") as f:
        json.dump(dict(an=time.time(), mum=m), f)
    return m


def okx(yol, **p):
    j = indir(f"https://www.okx.com/api/v5/market/{yol}", **p)
    if j.get("code") != "0":
        raise RuntimeError(f"OKX: {j.get('msg')}")
    return [(int(x[0]) // 1000, *(float(v) for v in x[1:5])) for x in j["data"] if x[8] == "1"]   # yalnız kapanmış mum


def okx_mum(ad, taban, gun):
    """Önbellekteki mumlara eksik olanları ekler; ilk seferde `gun` günlük geçmişi indirir."""
    kod, bar = SEMBOLLER[ad][0], {5: "5m", 60: "1H"}[taban]
    yol, m = os.path.join(ONBELLEK, f"{ad}_{taban}.json"), {}
    if os.path.exists(yol):
        with open(yol) as f:
            k = json.load(f)
        if k.get("gun", 0) >= gun:
            m = {x[0]: tuple(x) for x in k["mum"]}
    sinir = time.time() - gun * 86400
    hedef = max(m) if m else sinir
    yeni = okx("candles", instId=kod, bar=bar, limit=300)
    while yeni:
        m.update((x[0], x) for x in yeni)
        en = min(x[0] for x in yeni)
        if en <= hedef:
            break
        time.sleep(.11)                      # OKX sınırı: 2 saniyede 20 istek
        yeni = okx("history-candles", instId=kod, bar=bar, limit=300, after=en * 1000)
    out = [m[t] for t in sorted(m) if t >= sinir]
    os.makedirs(ONBELLEK, exist_ok=True)
    with open(yol, "w") as f:
        json.dump(dict(gun=gun, mum=out), f)
    return out


def kirilim(g):
    """Günlük mumlarda son kırılım: 1 yukarı, -1 aşağı, 0 yok."""
    for i in range(len(g) - 1, max(KIRILIM_GUN, len(g) - KIRILIM_OMUR) - 1, -1):
        once = g[i - KIRILIM_GUN:i]
        if g[i][4] > max(x[2] for x in once): return 1
        if g[i][4] < min(x[3] for x in once): return -1
    return 0


def taranacaklar(simdi, acik):
    """Hafta sonu forex kapalı. Aday kriptolardan yalnız kırılım yapanlar ve açık sinyali olanlar taranır.
    Döner: {ad: yeni sinyal aranacak mı}"""
    out = {}
    if _yerel(simdi, "forex").weekday() < 5:
        out = {ad: True for ad in SEMBOLLER if not kripto(ad)}
    out.update({k + "USDT": True for k in KRIPTO_SABIT})
    for k in KRIPTO_ADAY:
        ad = k + "USDT"
        try:
            y = kirilim(sorted(okx("candles", instId=SEMBOLLER[ad][0], bar="1Dutc", limit=60)))
        except (RuntimeError, KeyError, IndexError, ValueError) as e:
            print(ad, "kırılım bakılamadı:", e); y = 0
        if y:
            print(ad, "kırılım", "yukarı" if y == 1 else "aşağı")
        if y or ad in acik:
            out[ad] = bool(y)
    return out


def veri_al(ad, gun5=40):
    """(5 dakikalık, saatlik) mumlar: canlı fiyat + geçmiş."""
    piyasa(ad)
    if kripto(ad):
        try:
            return temiz(okx_mum(ad, 5, gun5)), temiz(okx_mum(ad, 60, 730))
        except (RuntimeError, KeyError, TypeError, IndexError, ValueError) as e:
            raise RuntimeError(f"{ad}: {e}") from None
    try:
        out = []
        for taban, aralik in ((5, "5m"), (60, "1h")):
            canli = coz_canli(indir(f"https://biquote.io/api/{SEMBOLLER[ad][0]}/ohlc", interval=aralik, limit=1000))
            out.append(temiz(ekle(gecmis_mum(ad, taban), canli)))
        return tuple(out)
    except (RuntimeError, KeyError, TypeError, IndexError) as e:
        raise RuntimeError(f"{ad}: {e}") from None


# ---------- ana akış ----------
def tara(d, ad, b5, b60, simdi, gonder=gonder, ara=True):
    piyasa(ad)
    masraf, harita = SEMBOLLER[ad][2], None
    for tr in d["islemler"]:
        if tr["ad"] != ad or tr["durum"] != "acik":
            continue
        bas = f"{'🟢 ALIŞ' if tr['d'] == 1 else '🔴 SATIŞ'} | #{ad}\n⏱ {AD[tr['dk']]}"
        for o in izle(tr, b5, masraf, 5):
            if tr["durum"] == "acik" or (o != "stop" and int(o[2]) < len(tr["tp"])):
                gonder(f"{bas}\n🎯 Kâr Al-{o[2]} gerçekleşti", yanit=tr["mesaj"])
                continue
            if o == "stop":
                ne = "⛔️ Zarar durdur çalıştı · işlem kapandı" + (f"\n(Önce Kâr Al-{tr['hit']} gerçekleşmişti)" if tr["hit"] else "")
            else:
                ne = f"🏁 Kâr Al-{o[2]} gerçekleşti · işlem kapandı"
            ham, taban = (b5, 5) if tr["dk"] <= 15 else (b60, 60)
            png = kapanis_gorseli(ham, tr, taban)
            gonder(f"{bas}\n{ne}\nSonuç: {tr['R']:+.2f}R", png, yanit=tr["mesaj"])
    for dk in ZAMAN if ara else ():
        ham, taban = (b5, 5) if dk <= 15 else (b60, 60)
        b = birlestir(ham, dk, taban)
        for s in sinyaller(b, dk, masraf)[-3:]:
            kim = f"{ad}|{dk}|{s['d']}|{s['t'].isoformat()}"
            kap = bitis(ham, s["t"], dk, taban)
            if kim in d["gonderilen"] or simdi - kap > timedelta(minutes=ZAMAN[dk][4]):
                continue
            # giriş kaçtıysa mesaj atma
            sonra = b5[bisect_left(b5, kap, key=lambda m: m.t):]
            risk = abs(s["giris"] - s["stop"])
            if sonra and (abs(sonra[-1].c - s["giris"]) > KACAN * risk or
                          any(s["d"] * ((m.l if s["d"] == 1 else m.h) - s["stop"]) <= 0 or
                              s["d"] * ((m.h if s["d"] == 1 else m.l) - s["tp"][0]) >= 0 for m in sonra)):
                continue
            harita = harita or Harita(b60)
            s["kl"] = harita.bul(s, dk)
            if KEYLEVEL_SART and not s["kl"]:
                continue
            no = gonder(mesaj(s, ad, dk), gorsel(b, s, ad, dk))
            d["gonderilen"] = (d["gonderilen"] + [kim])[-300:]
            d["islemler"].append(dict(ad=ad, dk=dk, d=s["d"], giris=s["giris"], stop=s["stop"], tp=s["tp"], hit=0,
                                      durum="acik", mesaj=no, izlenen=kap.isoformat(), bias=s["bias"],
                                      t=s["t"].isoformat(), tx=b[s["ix"]].t.isoformat(), t1=b[s["i1"]].t.isoformat(),
                                      hi=s["hi"], lo=s["lo"], kl=s["kl"]))


def rapor(d):
    """Kaybedenler dahil, gönderilen bütün sinyallerin karnesi."""
    sat = ["📊 Karne (kaybedenler dahil, masraf düşülmüş)"]
    for dk in ZAMAN:
        t = [x for x in d["islemler"] if x["dk"] == dk]
        k = [x for x in t if x["durum"] != "acik"]
        if t:
            sat.append(f"\n{AD[dk]}\n{len(k)} biten, {len(t) - len(k)} açık" +
                       (f"\nKazanan %{100 * sum(x['R'] > 0 for x in k) / len(k):.0f}, toplam {sum(x['R'] for x in k):+.2f}R" if k else ""))
    return "\n".join(sat)


def gecmis(veri):
    """Aynı kuralları geçmişe uygular, key level'lı ve key level'sız işlemleri ayrı gösterir."""
    sat = ["🧪 Geçmiş testi (masraf düşülmüş, işlem başına ortalama)"]
    har = {}
    for ad, v in veri.items():
        piyasa(ad); har[ad] = Harita(v[1])
    def yaz(R, ad):
        if not R:
            return f"{ad}: işlem yok"
        R.sort(key=lambda q: q[0]); y = len(R) // 2
        ort = lambda q: sum(x[1] for x in q) / len(q) if q else 0
        return (f"{ad}: {len(R)} işlem, kazanan %{100 * sum(x[1] > 0 for x in R) / len(R):.0f}, {ort(R):+.2f}R "
                f"(ilk yarı {ort(R[:y]):+.2f}, ikinci {ort(R[y:]):+.2f})")
    for dk in ZAMAN:
        var, yok = [], []
        for ad, (b5, b60) in veri.items():
            piyasa(ad)
            ham, taban = (b5, 5) if dk <= 15 else (b60, 60)
            for s in sinyaller(birlestir(ham, dk, taban), dk, SEMBOLLER[ad][2]):
                kap = bitis(ham, s["t"], dk, taban)
                tr = dict(s, hit=0, durum="acik", izlenen=kap.isoformat())
                izle(tr, ham, SEMBOLLER[ad][2], taban)
                if tr["durum"] != "acik":
                    (var if har[ad].bul(s, dk) else yok).append((kap, tr["R"]))
        sat.append(f"\n{AD[dk]}\n{yaz(var, '🗝 Key level var')}\n{yaz(yok, '▫️ Key level yok')}")
    sat.append("\nGeçmiş sonuç geleceği garanti etmez.")
    return "\n".join(sat)


def ornek():
    """Test mesajı için uydurma fiyatlar (gerçek piyasa değildir)."""
    piyasa("XAUUSD")
    import random
    for tohum in range(400):
        r, p, b = random.Random(tohum), 3700.0, []
        t = datetime(2026, 1, 5, tzinfo=UTC)
        while len(b) < 1500:
            if yerel(t).weekday() < 5:
                o = p; c = o + r.gauss(0, 7)
                b.append(Mum(t, o, max(o, c) + abs(r.gauss(0, 4)), min(o, c) - abs(r.gauss(0, 4)), c)); p = c
            t += timedelta(hours=1)
        s = [x for x in sinyaller(b, 60, .00012) if x["i"] > 300 and len(x["tp"]) == 2 and 1.5 < kat(x, x["tp"][1]) < 3]
        if s:
            return b, s[-1]


def main(mod="tara"):
    global SERI
    if mod == "kimlik":
        sohbet = {u["message"]["chat"]["id"] for u in api("getUpdates") if "message" in u}
        for c in sohbet:
            api("sendMessage", chat_id=c, text=f"Sohbet kimliğin (TELEGRAM_CHAT_ID):\n{c}")
        print(f"{len(sohbet)} sohbete kimlik gönderildi." if sohbet else "Önce Telegram'da botuna /start yaz, sonra tekrar çalıştır.")
        return 0 if sohbet else 1
    if mod == "test":
        b, s = ornek()
        s["kl"] = [("örnek order block", s["stop"] - 6, s["stop"] + 4)]
        gonder("✅ TEST MESAJI, gerçek sinyal değil. Fiyatlar uydurma.\n\n" + mesaj(s, "ORNEK", 60), gorsel(b, s, "ÖRNEK", 60))
        sat = []
        for ad in SEMBOLLER:
            try:
                x = veri_al(ad)[0][-1]
                sat.append(f"✅ {ad}: {fy(x.c)} ({x.t.astimezone(TR):%d.%m %H:%M})")
            except Exception as e:
                sat.append(f"❌ {e}")
        kir = [ad for ad in taranacaklar(datetime.now(UTC), set()) if kripto(ad)]
        sat.append("\nŞu an taranan kriptolar: " + ", ".join(kir))
        gonder("Fiyat kontrolü\n" + "\n".join(sat))
        return int(any("❌" in x for x in sat))
    if mod == "gecmis":
        for baslik, kr in (("FOREX VE EMTİA", False), ("KRİPTO", True)):
            veri = {ad: veri_al(ad, 60) for ad in SEMBOLLER if kripto(ad) == kr}
            for SERI in (2, 1):
                s = f"{baslik}, CISD en az {SERI} mum\n" + gecmis(veri)
                print(s); gonder(s)
        return 0
    d = dict(gonderilen=[], islemler=[], hafta="", gun="")
    if os.path.exists(DURUM):
        with open(DURUM, encoding="utf-8") as f:
            d.update(json.load(f))
    simdi, hata = datetime.now(UTC), 0
    try:
        liste = taranacaklar(simdi, {x["ad"] for x in d["islemler"] if x["durum"] == "acik"})
        for ad, ara in liste.items():
            try:
                tara(d, ad, *veri_al(ad), datetime.now(UTC), ara=ara)
            except Exception as e:
                hata += 1; print(ad, e)
        yer = simdi.astimezone(TR)
        hafta = yer.strftime("%G-%V")
        if yer.weekday() == 5 and yer.hour >= 10 and d["hafta"] != hafta and d["islemler"]:
            gonder(rapor(d)); d["hafta"] = hafta
        d["gun"] = yer.strftime("%Y-%m-%d")
    finally:
        with open(DURUM, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
    print(f"Tarama bitti, hata: {hata}")
    return int(hata == len(liste))


if __name__ == "__main__":
    secim = sys.argv[1] if len(sys.argv) > 1 else "tara"
    if secim == "surekli":       # kendi bilgisayarında ya da sunucuda: her 5 dakikalık mum kapanınca tarar
        while True:
            try:
                main("tara")
            except Exception as e:
                print("hata:", e)
            time.sleep(300 - (time.time() - 10) % 300)
    sys.exit(main(secim))
