# Stream Hub

Stream Hub, ağdaki Odroid tabanlı HLS, RTMP, RTSP ve UDP/RTP multicast yayın oynatıcılarını merkezi bir web panelinden keşfetmek, izlemek ve yönetmek için geliştirilen sistemdir.

> **Cihaz oynatıcısı: v0.1.12 — öncelikli yayın kararlılık düzeltmesi**
>
> Odroid C4, Ubuntu 22.04/aarch64 ve TrueNAS SCALE üzerinde gerçek cihazlarla
> kurulum, golden-image klonlama, merkezi config, reboot ve yayın oynatma
> akışları doğrulandı. 13 cihazlık canlı filoda tek kalıcı MPV süreci ve IPC
> `loadfile replace` ile siyah ekransız yayın geçişi devreye alındı. v0.1.2 ile
> HLS yanında RTMP/RTMPS config, kaynak ön kontrolü ve sağlık ölçümü canlıda
> doğrulandı. v0.1.7 ile UDP/RTP multicast oynatma, ortak yayın kütüphanesi,
> TXT/JSON toplu içe aktarma, arama ve toplu silme tamamlandı. Canlı Hub 13
> cihazlık filoda ve 42 kayıtlı yayın kaynağıyla doğrulandı.

Sistem 15 Odroid cihazını merkezi olarak yönetmek üzere tasarlanmıştır. Cihazlar Hub olmasa da son geçerli oynatma listesiyle bağımsız çalışmaya devam eder.

## v0.1.14 — uzaktan güncelleme ve ilerleme sayacı

Cihaz yazılımı panelden güncellenebilir; doğrulanamayan sürüm cihazda
kendiliğinden geri alınır. Oynatıcı ilerlemesini bildirir, Hub donmuş
oynatıcıyı ayırt eder. Ayrıntılar ve sınırlar:
[v0.1.14 sürüm notları](docs/releases/v0.1.14.md).

## v0.1.12 — öncelikli yayın kararlılığı

MPV sorguları artık istek kimliğiyle eşleştirilir; araya giren olay bildirimleri
yayın arızası sayılmaz. Tek seferlik IPC hatası veya idle örneği oynatma listesini
yeniden başlatmaz; sürekli hata ve gerçekten durmuş oynatma için watchdog korunur.
Yükleme başlangıcında kısa idle toleransı vardır.

Önceliği devralma ve ana kaynağa geri dönme kontrolleri yalnız metadata değil,
gerçek medya karesi çözüldüğünü doğrular. Öncelikli yayın oynarken arka plan
probe'u başarısız olsa bile akış ilerliyorsa yayın bırakılmaz; gerçek durma/EOF
ve fallback davranışı oynatıcı üzerinden izlenir. Sabit veya siyah görüntü için
yeni bir arıza kuralı eklenmemiştir. Bu cihaz düzeltmesi Hub v0.1.11 ile uyumludur.

## v0.1.11 — yayın bazlı ana/yedek kaynak

[v0.1.11 sürüm notları](docs/releases/v0.1.11.md).

Her yayın satırında **Fallback** seçeneği ve açılan yedek adres alanı bulunur.
Yedek adres alanındaki öneriler ortak kaynak havuzundan gelir. **Kaydet ve gönder**
ile yalnız ilgili cihazın ayarı uygulanır. Varsayılan olarak fallback kapalıdır;
eski listeler ve ses ayarları değişmez. Yedek adres ana adresten farklı olmalıdır.
Fallback için cihaz agent'ı en az v0.1.11 olmalıdır. Hub daha eski cihaza bu
özelliğin sessizce etkisiz kalacağı bir ayarı göndermek yerine güncelleme ister.

Ana adres erişilemiyorsa veya oynatma durur/donarsa, sağlıklı yedek adres aynı
yayın kimliğiyle oynatılır. Yedekteyken cihaz ana adresi arka planda kontrol eder;
en az 15 saniyelik bekleme ve iki ardışık başarılı kontrolden sonra ana adrese
döner. Kontroller tamamlandıktan sonra 5 saniye beklenir; ağ zaman aşımı da
eklendiğinden geçişler anlık değildir ve kesintisiz geçiş garantisi verilmez.
Ana/yedek geçişleri listedeki öğenin süre sayacını başlatmaz; kalan süre devam
eder. İkisi de kullanılamıyorsa normal listedeki diğer yayına geçilir.

Öncelikli yayının yedeği de önceliği korur ve süre sınırı olmadan oynar. İki
kaynak da başarısızsa normal listeye dönülür. Hub kapalı olsa da cihaz son
kaydedilmiş ana/yedek ayarıyla çalışır. Hub cihaz listesinde **Ana kaynak** /
**Yedek kaynak** göstergesi, o anda gerçekten kullanılan adresi belirtir.
Mevcut yayın sağlık rozeti ana adresin erişim/medya kontrolünü gösterir;
yedekte oynatma bu rozeti ana adres için yeşile çevirmez.

Siyah görüntü veya sabit resim için yeni bir arıza kuralı eklenmemiştir.

## v0.1.10 — öncelikli yayın, normal listeye dönüş ve USB ses politikası

Öncelikli yayın ve normal listeye dönüş pilot kullanımda kullanıcı tarafından
kabul edildi. **Normal listeye dönüşte kısa bir kopma olabilir**; kesintisiz
veya kesinlikle siyahsız dönüş garantisi verilmez. Normal kaynak oynatılamazsa
mevcut watchdog oynatıcıyı yeniden başlatabilir. Ayrıntılar:
[v0.1.10 sürüm notları](docs/releases/v0.1.10.md).

Cihazın oynatma listesinde bir kaynağın **Öncelikli** kutusunu işaretleyip
**Kaydet ve gönder** ile uygulayın. Cihaz başına en fazla bir öncelikli kaynak
seçilebilir; etkinleştirmek için kaynağın **Aktif** kutusu da açık olmalıdır.
Kaynak sağlıklıyken normal döngü askıya alınır; öncelikli kaynağın süre alanı
bu modda dikkate alınmaz. Kaynak kapanınca askıya alınan normal öğe baştan
oynatılır, ardından normal liste sırası sürer. Kaydedilmiş liste değiştirilmez.
Öncelik seçilmediyse önceki oynatma davranışı korunur.

Yalnız seçilen kaynak arka planda kontrol edilir: kontrol tamamlandıktan sonra
5 saniye beklenir. İki ardışık başarılı kontrol devralır, üç başarısız kontrol
önceliği kaldırır. Açılışta cihazlar 0–5 saniye dağıtılır; bir kontrol en fazla
12 saniye sürer. Dolayısıyla devralma ve geri dönüş anlık değildir. Player'ın
mevcut oynatma ilerlemesi denetimi ayrıca korunur; oynatılamayan öncelikli
kaynak 15 saniye beklemeye alınır ve yeniden iki başarılı kontrol gerektirir.
Öncelikli kaynak kapanıp/donup normal listeye dönülürken MPV IPC hâlâ yanıt
veriyorsa MPV yeniden başlatılmaz; aynı pencere üzerinde normal kaynak
`loadfile replace` ile açılır. Yalnız MPV yanıt vermiyorsa yeniden başlatılır.
Pilot kabulü bu davranışı ve normal listeye dönüşte olası kısa kopmayı kapsar;
tamamen kesintisiz dönüş bu sürümün kabul şartı değildir.
Hub kapalıyken de karar cihaz üzerinde verilir. Normal kaynak yokken ve
öncelikli kaynak çevrimdışıyken cihaz bekler.

Sağlık, kaynak erişimi/medya bilgisine dayanır; siyah veya sabit görüntü
"yayın kapalı" anlamına gelmez. Yayın sunucusu etkinlik dışında da sağlıklı
bir akış sunuyorsa bu özellik kendiliğinden etkinlik başlangıcını anlayamaz.
Öncelikli yayın, etkinlik bitince gerçekten kapanan ayrı bir kaynak olmalıdır.

Yeni paketler USB ses kartının donanım seviyesini açılışta ve yeniden
takıldığında yüzde 100'e getiren politikayı da içerir. Bu işlem sesi açmaz;
Hub ses aç/kapat, ses seviyesi ve USB/HDMI seçimi geçerliliğini korur.

## Bileşenler

### v0.1.8 ses yönetimi

Her Odroid için Hub cihaz panelinden ses aç/kapat, yüzde 0–100 player seviyesi
ve varsayılan/HDMI/USB çıkışı seçilebilir. Ayarlar oynatma listesiyle birlikte
**Kaydet ve gönder** üzerinden uygulanır ve reboot sonrası korunur. Varsayılan
ses kapalıdır. USB çıkışı açıkça seçilmişken kart yoksa HDMI'a otomatik geçilmez.
Player seviyesi amplifikatör ve kartın fiziksel/mixer seviyesinden bağımsızdır;
ilk kullanımı düşük sesle doğrulayın. Yeni public imaj boş liste ve kapalı sesle
başlar; canlı yayınlar ve yönetici parolaları imaja dahil edilmez.

- `device/agent`: Sürümlü cihaz API'si, güvenli config ve sağlık telemetrisi
- `device/player`: Hub'dan bağımsız HLS/RTMP/RTSP/UDP/RTP oynatma döngüsü
- `device/installer`: Veri korumalı Odroid kurulumu, systemd ve journal sınırları
- `hub/backend`: Cihaz envanteri, heartbeat, komut ve config yönetimi
- `hub/ui`: Merkezi yönetim paneli
- `tests`: Cihaz modelleri, depolama ve API doğrulama testleri

## Güncel durum

Cihaz çalışma katmanı, mDNS/sabit URL discovery, heartbeat, Hub cihaz envanteri,
cihaz isimlendirme, merkezi config senkronizasyonu, reboot/player-restart komut
kuyruğu, yayın sağlık kontrolü ve merkezi web arayüzü tamamlandı. Her cihazın
oynatma listesi en fazla 50 yayın bağlantısını destekler.
Yayın adresleri `http://`, `https://`, `rtmp://`, `rtmps://`, `rtsp://`,
`rtsps://`, `udp://` ve `rtp://` protokollerini kabul eder. UDP/RTP hedefleri
yalnız `224.0.0.0/4` IPv4 multicast aralığı ve açık bir UDP portuyla kabul
edilir. HLS sağlığı manifest içeriğiyle; RTMP, RTSP, UDP ve RTP sağlığı
`ffprobe` ile ölçülür. RTSP ön kontrolünde routed ağlarda daha kararlı
davranması için TCP taşıması kullanılır.

Hub yayın kütüphanesi cihaz playlist'lerinden bağımsızdır. TXT veya JSON
dosyasından en fazla 500 kayıt tek işlemde içe aktarılabilir; kayıtlar ID ya da
URL ile aranabilir, toplu seçilip silinebilir. Kütüphaneden bir cihaza eklenen
kaynaklar başlangıçta devre dışıdır ve operatör açıkça **Kaydet ve gönder**
demeden cihaz config'i değişmez.

Sahada doğrulanan başlıca akışlar:

- Ubuntu Minimal üzerine tek komut Odroid kurulumu;
- TrueNAS SCALE üzerine Hub kurulumu ve kalıcı SQLite verisi;
- farklı routed subnet'lerden sabit Hub URL ile heartbeat;
- benzersiz kimlik üreten ve root filesystem'i büyüten golden-image klonlama;
- Hub'dan playlist gönderimi, player restart ve cihaz reboot;
- yayınlar arasında SDL penceresini kapatmayan kalıcı MPV ve IPC tabanlı temiz
  geçiş;
- yedi gün/1 GB ile sınırlandırılmış cihaz logları;
- cihaz ve yayın sağlık bilgilerinin web arayüzünde izlenmesi.
- ortak yayın kütüphanesi, dosyadan toplu içe aktarma, arama ve toplu silme;
- MPEG-TS/UDP ve RTP multicast kaynaklarının düşük gecikmeli oynatılması.

Ses sürümü ayrıntıları için [v0.1.8 release notlarına](docs/releases/v0.1.8.md),
yayın kütüphanesi için [v0.1.7](docs/releases/v0.1.7.md), multicast altyapısı için
[v0.1.6](docs/releases/v0.1.6.md) ve önceki RTSP/watchdog kabulü için
[v0.1.4](docs/releases/v0.1.4.md) notlarına bakın.

Yerel doğrulama:

```bash
python -m venv .venv
.venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest
```

Odroid kurulum bilgisi için [device/README.md](device/README.md), cihaz API sözleşmesi için [docs/device-api-v1.md](docs/device-api-v1.md), keşif akışı için [docs/discovery-and-heartbeat.md](docs/discovery-and-heartbeat.md), merkezi komut akışı için [docs/central-management.md](docs/central-management.md) dosyasına bakın.

Bağımsız Odroid ve Hub dağıtım arşivlerini üretme ve tek komutla kurma bilgisi için [docs/installation-packages.md](docs/installation-packages.md) dosyasına bakın.

Klon güvenli golden-image üretimi için [docs/golden-image.md](docs/golden-image.md)
dosyasına bakın. Canlı cihazdan alınmış özel disk imajları kimlik bilgileri
içerebileceği için dağıtılmaz. v0.1.7 GitHub Release içinde ayrıca özel
kimlikleri temizlenmiş ve default hesaplara döndürülmüş public Odroid C4 imajı
bulunur. Bu imaj HLS, RTMP/RTMPS, RTSP/RTSPS, UDP/RTP multicast, siyah ekransız
geçiş ve otomatik donma/reconnect watchdog özelliklerini birlikte içerir.

Proje kararları ve public ilerleme kayıtları için [stream_hub_change_log.md](stream_hub_change_log.md) dosyasına bakın.
