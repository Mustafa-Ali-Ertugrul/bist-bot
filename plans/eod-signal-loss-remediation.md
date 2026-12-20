# BIST Bot EOD Sinyal Kayıpları — Uygulama Planı

## Amaç

Gün sonu kapanışlarında oluşan zararları azaltmak ve sinyal sonuçlarını tekrar üretilebilir biçimde ölçmek. Mevcut `results/signal_outcomes.csv` bulguları başlangıç kabul edilir: 48 takipli işlemde 9 `TARGET_HIT`, 14 `STOP_HIT`, 25 `EOD_CLOSE`, 16 net kârlı işlem ve toplam `-1.221,46 TL` net sonuç vardır.

## Kapsam ve invariants

- Mevcut kullanıcı değişiklikleri korunur; yalnızca aşağıdaki outcome/sinyal yüzeylerine dokunulur.
- Canlı işlem veya gerçek emir akışı değiştirilmez; ilk uygulama paper/outcome tracking kapsamındadır.
- `TARGET_HIT`, `STOP_HIT`, `EOD_CLOSE`, `MAX_HOLD` semantiği tekilleştirilir.
- Giriş zamanı, kullanılan fiyat barı ve seans durumu aynı olay olarak kaydedilir.
- Her yeni filtre eski baseline ile karşılaştırılabilir olmalıdır.
- Backtest sonucu olmadan stop/hedef formülleri ve trailing katsayısı değiştirilmez.

## Bulgular

1. 25 EOD işleminin brüt toplamı `-21,45 TL`, net toplamı `-478,91 TL`; EOD grubundaki zararın büyük kısmı maliyettir.
2. 14 stop işleminin net toplamı `-2.768,34 TL`; ana ekonomik kayıp stop tarafındadır.
3. Geç saat girişleri ve gün sonuna yakın yeni pozisyon açılması yüksek risklidir.
4. Tracker, scanner tarafından persistence için filtrelenmiş sinyaller yerine ham `signals` listesini outcome işlemine veriyor.
5. Seans dışı giriş, cooldown eksikliği, giriş/fiyat barı hizası ve EOD bar kontaminasyonu regression riski oluşturuyor.
6. EOD grubunda brüt zarar `-21,45 TL`, net zarar `-478,91 TL`; stop grubunda net zarar `-2.768,34 TL`. EOD düzelse bile hedef+stop çekirdek grubu yaklaşık `-742,55 TL` net kalır; stop/giriş kalitesi ayrı bir fazdır.

## Adımlar

### 1. Baseline ve bekçi araçları

**Dosyalar:** `results/signal_outcomes.csv`, `tests/`, yeni küçük bir analiz/test yardımcı yüzeyi.

- Baseline sayaçlarını sabitle: işlem sayısı, outcome dağılımı, net PnL, gross PnL, maliyet, geç giriş sayısı, sembol bazlı tekrarlar.
- Üç outcome grubunun tamamı için `gross_pnl`, `net_pnl`, maliyet, yüzde getiri, R-katı, saat dilimi, işlem günü ve sembol yoğunlaşması raporlansın; yalnızca EOD değil stop çekirdeği de görünür olsun.
- `TradingCosts` ile replay `CostSchedule` aynı örnek işlemde bps/kuruş düzeyinde karşılaştırılsın; maliyet modeli tekilleşmeden cutoff veya maliyet filtresi seçilmesin.
- Sonuç kayıtlarında duplicate `signal_id`, seans dışı `entry_ts`, EOD bar kapsamı ve hedef/stop tutarlılığı için fail-fast denetimler ekle.
- Bekçi çıktısı JSON/Markdown olarak `results/` altında üretilecek; ham secret veya dış veri yazılmayacak.
- **Çıkış kriteri:** Baseline raporu mevcut 48 satırla aynı sayıları verir ve testler deterministiktir.

### 2. Giriş kapıları ve olay semantiği

**Dosyalar:** `src/bist_bot/services/signal_outcome_tracker.py`, `src/bist_bot/config/subsettings.py`, `tests/test_signal_outcome_tracker.py`.

- Outcome tracker yalnızca canonical actionable buy sinyallerini açsın; scanner’daki persistence/dedup sonucu ile aynı sinyal kümesi kullanılsın.
- Bu adımın sonunda mevcut 48 kayıt yeni semantiğe göre yeniden sınıflandırılsın. Her değişiklik/düşüş `OFF_SESSION`, `DUPLICATE_SIGNAL`, `PRE_ENTRY_CONTAMINATION`, `NO_TRIGGER_BAR` veya `CANONICAL_FILL_RULE` nedeni ile raporlansın; bu rapor olmadan parametre optimizasyonuna geçilmesin.
- BIST seansı açık değilse yeni pozisyon açılmasın; mevcut pozisyonların reconcile/close davranışı korunup test edilsin.
- Giriş için sinyal timestamp’i ile kullanılan trigger barı hizalansın; veri yoksa trend barına sessiz fallback yapılmasın ve açık `UNTRACKED_NO_TRIGGER_BAR` metriği/logu üret.
- EOD zamanı tek bir market-calendar kaynağından alınsın; 18:00 sürekli kapanış ile 18:10 seans kapanışı ayrımı testlerle açıklaştırılsın.
- Aynı bar stop/hedef çakışmasında konservatif `STOP_HIT` önceliği, gap-through dolumda long için bar açılışı/limit kuralı ve bar zaman damgası konvansiyonu açıkça test edilsin.
- **Çıkış kriteri:** Hafta sonu/seans dışı giriş yok; giriş öncesi günlük high/low MFE/MAE veya hit üretmiyor; mevcut stop/target/EOD testleri yeşil.

### 3. Geç giriş cutoff matrisi

**Dosyalar:** `src/bist_bot/services/signal_outcome_tracker.py`, `src/bist_bot/config/subsettings.py`, ilgili testler.

- `OUTCOME_ENTRY_CUTOFF_TR` ayarı ekle; başlangıç varsayılanı davranışı değiştirmeden opt-in olsun.
- Replay üzerinde `15:00`, `15:30`, `16:00`, `16:30` TR cutoff hücrelerini karşılaştır.
- Her hücrede işlem sayısı, EOD brüt/net PnL, stop/target oranı, expectancy ve maliyet payı raporlansın.
- Cutoff seçimi yalnızca önceden sabitlenmiş kronolojik OOS sonuçlarıyla yapılacak; cutoff ile swing çıkış politikası ayrı deneyler olarak değerlendirilecek ve küçük örneklemde “kârlı garanti” iddiası yapılmayacak.
- **Çıkış kriteri:** Seçilen cutoff için baseline’a karşı ham sonuç ve test kanıtı bulunur.

### 4. Cooldown, duplicate ve maliyet filtresi

**Dosyalar:** `signal_outcome_tracker.py`, `scanner.py`, `subsettings.py`, ilgili testler.

- Stop sonrası aynı sembolde en az 1–2 seans cooldown davranışını ayarlanabilir yap.
- Aynı gün hedef/stop/EOD kapanan sembolde tekrar giriş politikasını açıkça uygula.
- Scanner’ın persistence için kullandığı dedup edilmiş sinyaller ile outcome tracker’ın açtığı sinyaller aynı listeyi kullansın.
- Hedef mesafesi round-trip maliyet + güvenlik marjının altında olan işlemleri ölçülebilir biçimde filtrele; varsayılanı backtest sonucu seç.
- **Çıkış kriteri:** GSRAY/ALARK/KRDMD gibi tekrar kümelerinde beklenen giriş sayısı azalır; duplicate/cooldown testleri geçer; maliyet filtresi hedefi maliyet altında olan işlemleri reddeder.

### 5. EOD mi swing mi: çıkış politikası karşılaştırması

**Dosyalar:** replay/backtest yüzeyi ve yalnızca sonuç kanıtı sonrası tracker ayarları.

- Mevcut EOD baseline ile şu varyantları karşılaştır: EOD, EOD+breakeven, 3 seans, 5 seans, ATR trailing, günlük ATR stop/hedef.
- Aynı maliyet modelini kullan; `TradingCosts` ve replay `CostSchedule` farkı Adım 1’de giderilmeden bu deney başlatılmaz.
- OOS geçiş kriterleri: minimum bağımsız işlem günü/cluster-düzeltilmiş örneklem ile expectancy > 0, profit factor >= 1,25 ve max drawdown <= %10; N küçükse sonuç “kararsız” olarak raporlanır.
- **Çıkış kriteri:** Kazanan politika kanıtla seçilir; kanıt yoksa mevcut davranış korunur.

### 6. İzleme bekçileri ve güvenli rollout

**Dosyalar:** `tests/`, `results/`, ilgili log/metric yüzeyi.

- Her scan sonrasında: seans dışı giriş, cutoff ihlali, duplicate ticker, negative net after target, EOD maliyet oranı, stale bar ve EOD bar contamination kontrolü.
- Her kapanışta `signal_id`, ticker, entry/exit timestamps, bar source, outcome, fill rule ve cost model kaydedilsin.
- Canlı scanner akışı bekçi ihlalinde durdurulmaz; varsayılan `WARN_ONLY` fail-open olur. `FAIL_FAST` yalnızca CI/offline replay ve veri yazım kapısında kullanılabilir.
- İlk rollout paper/outcome tracking üzerinde; 48 eski kaydı yeni semantik ile yeniden sınıflandıran karşılaştırma raporu alınmadan canlı davranışa geçilmemeli.
- **Çıkış kriteri:** targeted pytest, `ruff check .`, outcome baseline guard ve regression raporu yeşil.

## Bağımlılıklar ve paralellik

- Adım 1 önce gelir.
- Adım 2 ve backtest harness hazırlığı aynı anda yürüyebilir; aynı dosyaya yazılırsa sıraya alınır.
- Adım 3 ve 4, Adım 2’nin semantiği sabitlendikten sonra yapılır.
- Adım 5, Adım 1–4’ün replay girdileri hazır olduktan sonra yapılır.
- Adım 6 tüm uygulama adımlarının son doğrulama kapısıdır.

## Riskler

- 48 işlem küçük örneklemdir; parametre overfit riski yüksektir.
- Yahoo/harici bar verisi canlı beslemeyle birebir aynı olmayabilir.
- Mevcut working tree’de ilgili olmayan çok sayıda değişiklik vardır; bu plan yalnızca listelenen dosyaları kapsar.
- EOD kapanışını kaldırmak pozisyon riskini artırabilir; açık risk limiti ve max-hold olmadan yapılmaz.

## Gemini Neon XHigh inceleme isteği

Plan, uygulamadan önce `gemini-4-neon-xhigh` ile şu sorular üzerinden eleştirilecek:

1. EOD maliyet teşhisi ve geç giriş cutoff bulguları kod/CSV ile uyumlu mu?
2. Adımların sırası ve rollback noktaları yeterli mi?
3. Hangi kapı veya test eksik?
4. Hangi öneri küçük örneklemde overfit riski taşıyor?
5. Minimal ve güvenli uygulama sırası nedir?

## Faz 1.6 — Trigger Freshness Alignment Planı

### Amaç

`SignalOutcomeTracker` ile scanner’ın intraday bar freshness sözleşmesini tekilleştirmek. Tamamlanmış 15 dakikalık barın wall-clock sinyal zamanından 18–20 dakika geride olduğu normal veri akışında geçerli sinyalin `PRE_ENTRY`/`STALE` diye kaybedilmesini önlemek; gelecekteki, bozuk veya gerçekten bayat barları izlemeye almamak.

### Kapsam dışı

- Cutoff, cooldown, maliyet filtresi veya swing davranışı açılmayacak.
- Stop/hedef/trailing hesapları değişmeyecek.
- Scanner sinyal üretim eşiği ve Telegram bildirimleri değişmeyecek.
- Gerçek emir/broker akışı değişmeyecek.

### Kanonik zaman sözleşmesi

- Intraday DataFrame timestamp’i bar açılışıdır.
- Repo veri sözleşmesi korunur: timezone-aware index UTC’ye çevrilir; timezone-naive `DatetimeIndex` UTC kabul edilir. `pd.NaT`, `None`, `RangeIndex`/integer index, parse edilemeyen timestamp ve non-finite OHLC açık rejection reason üretir. Bu faz provider/schema normalizasyonunu değiştirmez.
- `bar_close = bar_open + MTF_TRIGGER_INTERVAL`.
- `bar_open > scan_time` ise bar gelecektedir ve reddedilir.
- `bar_open <= scan_time < bar_close` ise bar oluşmaktadır ve yeni outcome girişi `FORMING_BAR` ile reddedilir. `iloc[-2]` veya başka bir sessiz fallback kullanılmaz; engine’in fiyat/stop/hedef ürettiği `iloc[-1]` ile split-brain oluşmasına izin verilmez.
- Tamamlanmış bar için yaş `scan_time - bar_close` üzerinden hesaplanır.
- Yaş, scanner’ın `STALE_BAR_MAX_AGE_MINUTES` kapısıyla aynı sınırı kullanır. Ayrı bir 15 dakika pre-entry kapısı, scanner’ın kabul ettiği sağlıklı 18–20 dakika gecikmeyi reddetmemelidir.
- Signal ve scan timestamp’leri aware UTC olarak korunur; DataFrame’in repo sözleşmesine uygun UTC-naive index’i UTC kabul edilir. Ambiguous/bozuk timestamp açık rejection reason üretir; sessiz kabul edilmez.
- `1d` ve daha yavaş interval’ler bu intraday trigger sözleşmesine zorla sokulmaz; tracker yalnızca configured trigger interval’i intraday ise bar state machine uygular. Günlük freshness davranışı scanner’ın mevcut TR-session kuralıyla değişmeden kalır.
- Scanner ve tracker aynı ortak evaluator’ı farklı politika bayrağıyla kullanır: scanner `allow_forming=True` ile mevcut sinyal/drop/halt davranışını korur; tracker yeni outcome girişi için `allow_forming=False` kullanır. Bu ayrım parity testinde açıkça doğrulanır.
- `scan_time`, bar verisi fetch edildikten sonra alınan tek `eval_ts` olur; aynı değer freshness gate ve tracker handoff’una geçirilir. Tarama başındaki timestamp kullanılmaz.
- Açık pozisyon state’inde `entry_bar_open` ve `entry_bar_close` tutulur. MFE/MAE/hit güncellemeleri `bar_open >= entry_bar_close` olan barlarla başlar; giriş barı kontaminasyon yaratmaz ve ilk post-entry bar atlanmaz. Eski state’lerde alan yoksa mevcut `entry_ts` fallback’i açıkça korunur.
- Bu provenance filtresi yalnızca normal intraday `process_scan` yoluna uygulanır. `eod_pass=True` ve `reconcile_missed_sessions` günlük bar yolları mevcut `_eod_filter_market_data` sözleşmesiyle EOD_CLOSE/reconcile yapmaya devam eder; günlük `bar_open < entry_bar_close` bu yollarda EOD’yi engellemez.
- Normal intraday açık pozisyon güncellemesinde geçersiz veya giriş öncesi bar için OHLC ve close fiyatı birlikte atlanır; `signals` listesindeki `signal.price` fallback’i kullanılmaz. `MAX_HOLD` için mevcut `last_price` fallback’i korunur. `CSV_FIELDS` değişmez; provenance yalnızca open-state JSON ve yapılandırılmış loglarda tutulur.

### Uygulama adımları

1. **Ortak interval parser sözleşmesi**
   - Yeni saf modül `src/bist_bot/services/trigger_freshness.py` strict regex ile `15m`, `15min`, `1h`, `1d` ve açıkça desteklenen birimleri parse etsin; amount pozitif ve finite olsun. `0m`, `-15m`, `15m1`, `1h30m`, `15M`, boş/unknown/non-string/bool/overflow değerleri `INVALID_INTERVAL` olarak ele alınsın.
   - Scanner ve tracker aynı parser/timestamp extractor/bar-state evaluator’ı kullansın; circular import için ortak mantık scanner’a konulmasın.
   - `1d` ve üzeri interval’lerde temel veri bütünlüğü kontrolleri devam eder; yalnızca intraday forming/future/bar-close freshness state machine’i bypass edilir ve mevcut günlük TR-session freshness davranışı korunur.

2. **Tracker trigger validation**
   - Bar açılış/kapanış hesaplaması eklenip future, forming, completed ve stale durumları ayrıştırılsın.
   - Forming bar yeni girişte reddedilsin; `iloc[-2]` fallback’i yapılmasın. Açık pozisyonlarda aynı/eski barın MFE/MAE/hit güncellemesi için entry bar provenance kararı ayrıca test edilsin; sessiz giriş-öncesi high/low kullanımı kabul edilmez.
   - `TRIGGER_PRE_ENTRY_TOLERANCE_MINUTES` varsayılanı `0.0` olsun; bu değer kapalı anlamına gelsin ve effective limit `min(override, stale_max)` olarak türesin. Negatif/NaN/Inf ayar güvenli rejection/config error üretir; override hiçbir zaman scanner stale sınırını gevşetemez.
   - Reason precedence sabittir: `INVALID_INTERVAL` → `NO_TRIGGER_BAR` → `TIMESTAMP_MISSING`/`NAT_TIMESTAMP` → `MALFORMED` → `FUTURE_BAR` → `FORMING_BAR` → `STALE` → `PRE_ENTRY`.
   - Tracker yeni girişte `allow_forming=False`; normal intraday açık pozisyon güncellemesinde `bar_open >= entry_bar_close` sağlandığı sürece `allow_forming=True` olabilir. Bu iki yol ayrı test edilir.

3. **Gözlemlenebilirlik**
   - Rejection loglarında None-safe olarak `ticker`, `reason`, `bar_open`, `bar_close`, `scan_ts`, `signal_ts`, `interval_minutes`, `bar_age_minutes`, `signal_lag_minutes`, `max_age_minutes`, `timestamp_source`, `timestamp_tz_kind` alanları bulunsun.
   - `NO_TRIGGER_BAR`, `MALFORMED`, `TIMESTAMP_MISSING`, `NAT_TIMESTAMP`, `INVALID_INTERVAL`, `FUTURE_BAR`, `FORMING_BAR`, `PRE_ENTRY`, `STALE` reason’ları sabit metric mapping ve app metric defaults ile raporlansın. Mevcut genel no-trigger metriği korunur; trigger-specific counters dinamik key üretmeden eklenir.

4. **Regression test matrisi**
   - Tüm test zamanları açık UTC aware timestamp olur: 10:00 UTC = 13:00 TR seans içi.
   - Tamamlanmış bar: 10:00 barı (`bar_close=10:15`), 10:15:00 ve 10:15:20 scan → kabul.
   - Gerçekçi gecikme: 10:00 barı, 10:30:20 ve 10:35:00 scan → scanner freshness sınırı içinde kabul.
   - Sınır: 10:45:00 kabul, 10:45:01 `STALE` reddi (30 dakika max-age varsayımı).
   - Future bar: bar açılışı scan zamanından sonra → `FUTURE_BAR`.
   - Forming bar: bar açılışı scan öncesi, kapanışı scan sonrası → `FORMING_BAR`; `iloc[-2]` fallback yok.
   - UTC-naive repo index’i, aware UTC index, `pd.NaT`, RangeIndex, non-finite OHLC ve interval formatları → deterministik rejection/test.
   - `validate_dataframe()` çıktısıyla scanner-tracker parity testi ve ortak `now` kullanımı test edilsin.
   - EOD/reconcile muafiyeti: aynı gün açılmış legacy/provenance’lı pozisyon günlük EOD barıyla `EOD_CLOSE` kapanabilsin; reconcile_missed_sessions günlük barla çalışabilsin; eski open-state kaydında `entry_bar_close` yoksa `entry_ts` fallback’i test edilsin.
   - Intraday contamination: `bar_open < entry_bar_close` iken MFE/MAE/hit ve signal.price close fallback’i güncellenmesin; `bar_open >= entry_bar_close` ilk post-entry barı güncellesin.
   - Mevcut stop/target/EOD ve existing-position close testleri korunur.

5. **Doğrulama ve rollout**
   - Hedefli pytest, Ruff, compileall ve diff-check çalıştırılır.
   - WARN_ONLY canlı akış korunur.
   - Faz tamamlanmadan cutoff/cooldown flag’i açılmaz.
   - Gemini review sonrası yalnızca bu fazın dosyaları agentlere verilir.

### Çıkış kriterleri

- Scanner freshness ve tracker trigger validation aynı bar zaman sözleşmesini kullanır.
- 18–20 dakika gecikmeli tamamlanmış bar regression testi yeşildir.
- Future/stale/NaT/forming bar davranışı testlerle sabittir.
- Red logları kök neden teşhisi için yeterli alanları içerir.
- Canlı sinyal üretimi ve cutoff/cooldown davranışı değişmemiştir.

### Faz 1.6 dosya kapsamı

Dokunulacak dosyalar yalnızca:

- `src/bist_bot/services/trigger_freshness.py` (yeni saf ortak parser/evaluator)
- `src/bist_bot/config/subsettings.py` (yalnızca trigger tolerance varsayılanı/yorumu)
- `src/bist_bot/app_metrics.py` (sabit rejection counter defaults)
- `src/bist_bot/services/signal_outcome_tracker.py` (shared evaluator entegrasyonu ve None-safe log)
- `src/bist_bot/scanner.py` (minimal shared evaluator/tek scan_time hizası; drop/halt/fail-open davranışı değişmeyecek)
- `tests/test_trigger_freshness.py` (yeni parser/state/parity testleri)
- `tests/test_signal_outcome_tracker.py` ve `tests/test_freshness_gate.py` (eski beklentiler yeni sözleşmeye güncellenecek)

Ek kurallar:

- Scanner’ın mevcut drop/halt/fail-open oranları ve Telegram/sinyal üretim davranışı değiştirilmeyecek; yalnızca ortak evaluator’a bağlanıp aynı `eval_ts` geçirilecek.
- `.env` içinde eski `TRIGGER_PRE_ENTRY_TOLERANCE_MINUTES` override’ı kontrol edilecek. Acil rollback yolu mevcut Faz 1.5 davranışına dönmek için `TRIGGER_PRE_ENTRY_TOLERANCE_MINUTES=15.0` veya ilgili Faz 1.6 diff’inin geri alınmasıdır.
- Yeni ortak evaluator’ın scanner çağrısı `allow_forming=True`, tracker yeni giriş çağrısı `allow_forming=False`, tracker açık intraday pozisyon güncellemesi ise provenance filtresi sağlandığında `allow_forming=True` kullanır; bu sözleşme kod incelemesinde değiştirilemez.

Kesinlikle dokunulmayacak: `schemas.py`, `providers.py`, `engine.py`, `signal_outcome_watchdog.py`, `validate_signal_outcome_baseline.py`, `results/signal_outcomes.csv`, `db/`, `ui/runtime*.py`, `.github/workflows/`.

### Faz 1.6 Gemini XHigh uygulama kilidi

Gemini Neon XHigh son review’unda aşağıdaki sözleşmeler uygulama öncesi zorunlu olarak sabitlendi:

- Ortak evaluator parametrik çalışır: scanner `allow_forming=True, require_ohlc=False`; tracker yeni giriş `allow_forming=False, require_ohlc=True`; açık intraday pozisyon güncellemesi provenance filtresi sağlanırsa `allow_forming=True` kullanabilir.
- `eval_ts`, `fetch_multi_timeframe_all()` dönüşünden hemen sonra bir kez alınır ve freshness gate ile tracker’a aynı değer geçirilir. Tarama başındaki veya her tüketicide ayrı alınan zaman kullanılmaz.
- `eod_pass=True` ve `reconcile_missed_sessions` günlük barları intraday trigger validator’ından tamamen muaftır. Günlük EOD/reconcile close-only/pozitif finite close sözleşmesi korunur; `entry_bar_close` filtresi EOD’yi engelleyemez.
- Normal intraday açık pozisyon güncellemesinde `bar_open >= entry_bar_close` (legacy state için `entry_ts` fallback’i) sağlanmıyorsa high/low, close, last-price ve signal-price fallback güncellenmez. `MAX_HOLD` son geçerli `last_price` güvenliğini korur. `CSV_FIELDS` değişmez; provenance yalnızca open-state JSON/loglarda tutulur.
- Yeni girişte forming bar `FORMING_BAR` ile reddedilir; `iloc[-2]` veya sessiz geçmiş bar fallback’i yoktur. Scanner forming barı mevcut sinyal/drop/halt davranışını koruyarak kabul edebilir; bu bilinçli politika ayrımı parity testiyle sabitlenir.
- Scanner’da `require_ohlc=False` ve non-DataFrame/test stub/eksik OHLC için mevcut fail-open davranışı korunur; yalnızca `STALE` reason’ı mevcut drop/warn/halt yolunu tetikler. Tracker’da sonlu pozitif OHLC ve `high >= low` zorunludur.
- Reason precedence tek kaynakta sabittir: `NO_TRIGGER_BAR` → `MALFORMED` → `TIMESTAMP_MISSING` → `UNKNOWN_INTERVAL` → `MISALIGNED/FUTURE_BAR` → `FORMING_BAR` → `PRE_ENTRY` → `STALE`. Dinamik metric adı üretilemez; tüm reason ve update-skip sayaçları `app_metrics.py` defaults’a kaydedilir.
- Tam dosya sınırı sekizdir: `src/bist_bot/services/trigger_bar_policy.py` (yeni), `src/bist_bot/scanner.py`, `src/bist_bot/services/signal_outcome_tracker.py`, `src/bist_bot/app_metrics.py`, `tests/test_signal_outcome_tracker.py`, `tests/test_freshness_gate.py`, `tests/test_scanner.py`, `tests/test_app_metrics.py`. `subsettings.py` ve diğer dokunulmaz dosyalara bu fazda dokunulmaz; mevcut trigger tolerance ayarı korunur.
- Cutoff/cooldown/cost/swing flagleri kapalı kalır; scanner drop/halt/fail-open oranları, Telegram/sinyal üretimi, EOD/reconcile davranışı ve `CSV_FIELDS` değişmez.
