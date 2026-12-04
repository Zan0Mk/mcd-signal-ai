# MCD Signal AI (V3.2)

Monitor isyarat **XAUUSD M5** untuk entry **manual**. Tiada order dihantar ke broker.

```
GitHub Actions (setiap ~5 min)
  -> mcd_monitor.py   : Twelve Data (candle) + Biquote (quote) + kalendar berita
  -> signal_status.json  (dipaparkan oleh index.html / PWA)
  -> .mcd_signal_state.json (sejarah penuh, cache, giliran notifikasi)
  -> ntfy (notifikasi telefon)
```

## Fail

| Fail | Fungsi |
|---|---|
| `mcd_monitor.py` | Enjin isyarat, pemantauan TP/SL, kalendar, notifikasi |
| `validate_status.py` | Semak `signal_status.json` (dipanggil workflow) |
| `index.html`, `sw.js`, `manifest.webmanifest`, `icon*` | Dashboard dan PWA |
| `.github/workflows/mcd-monitor.yml` | Jalankan monitor setiap 5 minit |
| `.github/workflows/ci.yml` | Ujian dan semakan sintaks (hanya bila kod berubah) |
| `.github/scripts/commit_data.sh` | Commit fail data dan push dengan cuba semula |
| `test_*.py` | Ujian (`python -m unittest discover -p "test_*.py"`) |

Rahsia (GitHub → Settings → Secrets): `TWELVE_DATA_API_KEY`, `NTFY_TOPIC`.
Settings → Actions → General → Workflow permissions mesti **Read and write**.

## Peraturan isyarat

1. **Struktur** wajib: breakout, liquidity sweep, rejection atau engulfing. Arah candle, badan candle,
   jarak dari EMA21 dan volatiliti ATR juga wajib.
2. **Trend**: H1 dan M15 tidak boleh berlawanan; sekurang-kurangnya 2 daripada 5 timeframe searah
   dan tidak kurang daripada yang berlawanan.
3. **Skor 0-10** (faktor tidak bertindih): 4 undi indikator (EMA9/21, purata sesi, RSI, MACD) +
   3 mata trend (H1, M15, D1/H4) + 3 mata candle (breakout, badan kuat, tutup berhampiran hujung).
   Minimum **6**; gred A bermula 8.
4. **Pelaksanaan**: entry dikira pada harga ask (BUY) / bid (SELL) semasa isyarat, SL ikut struktur,
   TP = 1.5 x risiko sebenar. Disekat jika harga sudah lari > 0.30 ATR, spread > 15% jarak SL,
   ada berita +-30 minit, atau setup searah masih aktif (had 2 setup serentak).

## Keputusan setup

- TP/SL dinilai daripada **high/low setiap candle M5 yang sudah tutup** selepas candle isyarat, jadi
  larian yang lewat tidak terlepas sentuhan. Jika TP dan SL dalam satu candle, SL dikira dahulu.
  Gap melepasi SL dinilai pada harga buka; gap melepasi TP hanya dikreditkan pada TP.
- Quote disampel meliputi candle yang masih terbentuk.
- Setup yang belum selesai selepas **180 minit** menjadi `EXPIRED` (ditanda pada harga tutup terakhir,
  dikira dalam R tetapi bukan menang/kalah).
- Rekod lama (sebelum V3.2) yang diselesaikan lebih lama daripada tempoh setup ditanda `LEGACY_STALE`
  dan **dikecualikan** daripada statistik (masih disimpan dalam sejarah).

## Statistik

`performance` dalam `signal_status.json`: TP/SL/expired, win rate dengan selang yakin 95% (Wilson),
purata R, jumlah R, anggaran USD (lot 0.01), pecahan ikut sisi / strategi / skor, dan amaran sampel kecil
(< 30 keputusan). Pulang modal pada TP 1.5R ialah 40%. **Jangan percaya angka sebelum sampel besar**;
semak `by_score` untuk melihat sama ada skor tinggi benar-benar lebih baik sebelum menukar `MIN_SCORE`.

## Had API dan kos

Setiap larian guna 1 kredit Twelve Data (candle M5). Trend H1/M15/dll disimpan dalam cache ikut
tempoh candle masing-masing, kira-kira **490 kredit/hari** (pelan percuma: 800/hari, 8/minit).
Kalendar diambil sekali sejam; jika gagal, salinan cache (sehingga 72 jam) digunakan.
Semak sama ada pelan Twelve Data anda menyokong XAU/USD.

## Notifikasi

Setup baharu **dan** TP/SL/EXPIRED dimasukkan ke giliran dalam state, dihantar selepas state di-push
(`python mcd_monitor.py --flush`). Yang gagal dicuba semula sehingga 5 kali. Kunci unik mencegah
penghantaran berganda.

## Had yang perlu diketahui

- Keputusan dimodelkan daripada data Twelve Data/Biquote, bukan fill broker (HFM XAUUSDc berbeza).
- Cron GitHub tidak dijamin tepat (lewat 5-30 minit, kadang-kadang digugurkan).
- Jika `.mcd_signal_state.json` rosak, monitor **berhenti** dengan ralat (tidak menimpa sejarah);
  pulihkan fail daripada commit terdahulu.
- Commit data berlaku pada setiap larian (heartbeat untuk dashboard). Sejarah git akan membesar
  perlahan; fail awam dikekalkan kecil (60 baris sejarah, JSON padat).
