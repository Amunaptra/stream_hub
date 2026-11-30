# Stream Hub Odroid paketi

Bu paket Odroid cihazına yayın oynatıcıyı, cihaz agent'ını, systemd servislerini ve sınırlı journal politikasını kurar.

v0.1.10, cihaz başına bir öncelikli kaynağı destekler. Kaynağın hem Aktif hem
Öncelikli seçimi açık olmalıdır. Sağlıklı öncelikli kaynak normal listeyi
askıya alır; kapanınca normal listeye dönülür. Geri dönüşte kısa kopma olabilir.
Siyah video veya sabit resim otomatik olarak çevrimdışı sayılmaz.

## Kurulum

```bash
sudo ./install.sh
```

Varsayılan HDMI kullanıcısı `odroid` olmalıdır. Farklı bir kullanıcı gerekiyorsa:

```bash
sudo PLAYER_USER=kullanici_adi ./install.sh
```

Kurulum mevcut `/etc/stream-hub/playlist.json` ve cihaz kimliğini korur. Kurulum sonunda `stream-player.service`, `stream-agent.service` ve `http://127.0.0.1:8787/healthz` doğrulanır.

USB ses kartlarının desteklenen playback mixer seviyeleri kurulumda, açılışta
ve USB kart takıldığında yüzde 100/unmute yapılır ve ALSA durumu kaydedilir.
HDMI mixer'i, Hub ses seçimi ve player seviyesi değiştirilmez. Ses varsayılan
olarak kapalıdır; günlük seviye Hub ve amplifikatörden ayarlanır. Yeniden
takılan USB kartta donanım seviyesi yükselebileceğinden amplifikatör ve Hub
seviyelerini güvenli bir değerde tutun.
