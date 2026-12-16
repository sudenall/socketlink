# SocketLink Protokol Spesifikasyonu (v1)

> **Sahibi:** Sude · **Durum:** **Dondurulmuş (v1.0, 2026-10-20; v1.1 geriye uyumlu ek alan; v1.2 güvenlik, §8)**
>
> Bu doküman bütün ekibin uyduğu **sözleşmedir**. Server, client, UDP katmanı, dosya transferi ve testler bu dosyaya göre yazılır. Kodda bu dokümanla çelişen bir şey varsa **doküman doğrudur**, kod düzeltilir. Protokolde bir değişiklik gerekiyorsa önce bu dosya PR ile değiştirilir, sonra kod.
>
> **Dondurulmuş ne demek?** Paket formatı, mesaj tipi numaraları, payload alan adları ve hata kodları bu sürümde sabittir. Değişiklik gerekirse: (1) haftalık toplantıda ya da `#duyurular`'da konuşulur, (2) bu dosya PR ile güncellenir ve sürüm numarası artar (geriye uyumlu eklemeler v1.1, v1.2…; uyumsuz değişiklik v2), (3) ancak ondan sonra kod değişir. Yeni mesaj tipi 13'ten devam eder, mevcut numaralar asla değişmez.

---

## 1. Genel bakış

- Uygulama katmanı protokolü; hem **TCP** hem **UDP** üzerinde aynı paket formatıyla çalışır.
- Her mesaj bir **paket**tir: sabit 22 byte'lık **başlık (header)** + değişken uzunlukta **içerik (payload)**.
- Bütün sayılar **network byte order** (big-endian, `struct` formatında `!`).
- Metin her zaman **UTF-8**.
- Kontrol ve sohbet mesajlarının payload'ı **JSON**; dosya parçalarının payload'ı **ham byte**.

## 2. Paket formatı

```
 0       2       3       4       5       6              10             14             18             22
 +-------+-------+-------+-------+-------+--------------+--------------+--------------+--------------+------------
 | magic |version| type  | flags |reservd|     seq      |     ack      |    length    |   checksum   | payload...
 | "SL"  |  1B   |  1B   |  1B   |  1B   |   uint32     |   uint32     |   uint32     |   uint32     | length B
 +-------+-------+-------+-------+-------+--------------+--------------+--------------+--------------+------------
```

`struct` formatı: `HEADER_FORMAT = "!2sBBBBIIII"` → `HEADER_SIZE = 22`

| Alan | Boyut | Açıklama |
|---|---|---|
| `magic` | 2 B | Her zaman `b"SL"`. Farklıysa → `MalformedPacketError` |
| `version` | 1 B | `PROTOCOL_VERSION = 1`. Farklıysa → `VersionMismatchError` |
| `type` | 1 B | `MessageType` değeri (bölüm 3) |
| `flags` | 1 B | `PacketFlag` bitleri: `ACK_REQUIRED=1`, `RETRANSMISSION=2`, `ENCRYPTED=4` (payload şifreli, §8.2) |
| `reserved` | 1 B | Her zaman 0 (ileride kullanım için) |
| `seq` | 4 B | Sıra numarası. TCP'de bilgi amaçlı, UDP'de zorunlu (bölüm 6). ACK paketlerinde 0 |
| `ack` | 4 B | Yalnızca `ACK` paketinde anlamlı: alınan son sıralı paketin `seq` değeri |
| `length` | 4 B | Payload uzunluğu (byte). En fazla `MAX_PAYLOAD_SIZE = 60000` |
| `checksum` | 4 B | `zlib.crc32(header_checksum_alanı_0_iken + payload) & 0xFFFFFFFF` |

### 2.1 Checksum hesaplama
1. Header'ı `checksum = 0` ile paketle.
2. `crc = zlib.crc32(header + payload) & 0xFFFFFFFF`
3. Header'ı `checksum = crc` ile tekrar paketle.

Alıcı aynı işlemi yapar; sonuç farklıysa `BadChecksumError` → paket **atılır**, `checksum_errors` sayacı artar, `PACKET_CORRUPTED` olayı yayınlanır. Bağlantı **kapatılmaz**.

### 2.2 TCP'de çerçeveleme (framing)
TCP bir byte akışıdır, mesaj sınırlarını korumaz. Bu yüzden alıcı **her zaman**:
1. Tam olarak `HEADER_SIZE` byte okur (`recv` daha az döndürebilir → döngüyle tamamla: `_recv_exact(n)`),
2. `Packet.parse_header()` ile `length` değerini alır,
3. Tam olarak `length` byte daha okur,
4. `Packet.decode(header + payload)` çağırır.

`recv()` boş `b""` döndürürse karşı taraf bağlantıyı kapatmıştır → `ConnectionClosedError`.

### 2.3 UDP'de çerçeveleme
Bir UDP datagramı = bir paket. Ek çerçeveleme yok. Datagram boyutu `HEADER_SIZE + length` ile tutmuyorsa → `MalformedPacketError`.

## 3. Mesaj tipleri

| Değer | İsim | Yön | Payload | Kısa açıklama |
|---|---|---|---|---|
| 1 | `HELLO` | C→S | JSON | Bağlantıdan sonraki **ilk** paket; kullanıcı adı bildirir |
| 2 | `WELCOME` | S→C | JSON | HELLO kabul edildi |
| 3 | `CHAT` | C↔S | JSON | Sohbet mesajı (herkese veya tek kişiye) |
| 4 | `ACK` | ↔ | boş | Alındı bildirimi (yalnızca UDP modunda) |
| 5 | `PING` | C→S | boş | Heartbeat |
| 6 | `PONG` | S→C | boş | Heartbeat cevabı |
| 7 | `USER_LIST` | S→C | JSON | Çevrimiçi kullanıcılar (her giriş/çıkışta herkese) |
| 8 | `FILE_START` | C→S→C | JSON | Dosya transferi başlıyor |
| 9 | `FILE_CHUNK` | C→S→C | ham | Dosya parçası |
| 10 | `FILE_END` | C→S→C | JSON | Dosya transferi bitti |
| 11 | `ERROR` | S→C | JSON | Hata bildirimi |
| 12 | `BYE` | ↔ | JSON | Düzgün bağlantı kapatma |
| 13 | `AUTH_CHALLENGE` | S→C | JSON | HELLO'ya cevap: nonce, salt, PBKDF2 tur sayısı (§8.1) |
| 14 | `AUTH_RESPONSE` | C→S | JSON | Client nonce'u ve HMAC kanıtı (§8.1) |
| 15 | `ADMIN` | C→S | JSON | Yönetici komutu: kullanıcı atma (§8.3) |

> Değerler **asla** yeniden numaralandırılmaz. Yeni tip gerekirse 13'ten devam edilir.

## 4. Payload şemaları (JSON)

Alan isimleri **snake_case** ve tam olarak aşağıdaki gibidir. `timestamp` her zaman Unix zamanı (saniye, `float`, `time.time()`).

```jsonc
// HELLO (C→S)
{ "username": "sude" }

// AUTH_CHALLENGE (S→C) -- byte alanları hex metin
{ "nonce": "9f2c...", "salt": "41d0...", "iterations": 200000 }

// AUTH_RESPONSE (C→S)
{ "client_nonce": "77ab...", "proof": "e3c1..." }

// WELCOME (S→C) -- ilk şifreli paket; "role" bu hesabın rolü, "roles" herkesinki
{ "client_id": 7, "server_name": "SocketLink Server", "users": ["sude", "yusuf"],
  "role": "user", "roles": {"sude": "admin", "yusuf": "user"} }

// CHAT  (C→S)  -- to = null => herkese
{ "text": "Merhaba!", "to": null }

// CHAT  (S→C)  -- sunucu "from" ve "timestamp" ekler
{ "text": "Merhaba!", "to": null, "from": "sude", "timestamp": 1760688000.123 }

// USER_LIST (S→C)
{ "users": ["hamit", "sude", "yusuf"],          // alfabetik sıralı
  "roles": {"hamit": "viewer", "sude": "admin", "yusuf": "user"} }

// ADMIN (C→S) -- yalnızca admin rolü
{ "action": "kick", "target": "hamit" }

// FILE_START (C→S→C)
{ "transfer_id": 3, "filename": "notes.pdf", "size": 48213,
  "total_chunks": 48, "checksum": 2882382797, "to": "yusuf", "from": "sude" }
// "from" alanını sunucu ekler; "checksum" = bütün dosyanın CRC32'si

// FILE_END (C→S→C)
{ "transfer_id": 3 }

// ERROR (S→C)
{ "code": "USERNAME_TAKEN", "message": "Username 'sude' is already in use." }
// Dosya transferiyle ilgili hatalarda opsiyonel "transfer_id" taşır (v1.1):
{ "code": "UNKNOWN_USER", "message": "The recipient left.", "transfer_id": 131073 }

// BYE (↔)
{ "reason": "client_quit" }    // client_quit | server_shutdown | kicked_by_admin | timeout (kodda: ByeReason)
```

**FILE_CHUNK payload (ham):**
```
struct.pack("!II", transfer_id, chunk_index) + data      # data <= FILE_CHUNK_SIZE (1024) byte
```
`chunk_index` 0'dan başlar.

### 4.1 Kurallar
- Kullanıcı adı: `^[A-Za-z0-9_]{3,16}$`, büyük/küçük harf duyarsız benzersiz (`Sude` ve `sude` aynı kişi).
- `text`: boş olamaz, en fazla `MAX_CHAT_LENGTH = 2000` karakter.
- `transfer_id`: gönderen client tarafından üretilir ve **sunucu genelinde benzersizdir** (çünkü `FILE_CHUNK` gönderen taşımaz, yalnızca `transfer_id` taşır):
  `transfer_id = (client_id << 16) | sayaç`. `client_id` WELCOME'dan gelir (1–65535; sunucu bunu aşarsa başa sarar), `sayaç` göndericinin kendi sayacıdır (1–65535). Kodda: `make_transfer_id()` ve `transfer_id_client()` (`protocol.py`).
- Bilinmeyen JSON alanları **yok sayılır** (ileriye uyumluluk). Eksik zorunlu alan → `MALFORMED_PACKET`.

## 5. Akışlar (sequence)

### 5.1 Bağlanma
```
Client                         Server
  |--- (TCP connect / ilk UDP datagramı) --->|
  |--- HELLO {username} -------------------->|  kullanıcı adını doğrula
  |<-- AUTH_CHALLENGE {nonce, salt, iter} ---|
  |--- AUTH_RESPONSE {client_nonce, proof} ->|  HMAC kanıtını doğrula (§8.1)
  |<== WELCOME {client_id, users, role} =====|  başarılıysa; buradan sonra her paket şifreli (==)
  |<== USER_LIST (herkese) ==================|
        veya
  |<-- ERROR {AUTH_FAILED} ------------------|  ardından sunucu bağlantıyı kapatır
```
- Giriş bitmeden gelen başka herhangi bir paket → `ERROR NOT_AUTHENTICATED` + bağlantı kapatılır.
- Sunucu doluysa (`MAX_CLIENTS`) → `ERROR SERVER_FULL` + kapat.
- Client, `CONNECT_TIMEOUT` içinde WELCOME/ERROR almazsa bağlantıyı kapatır ve `ERROR` olayı yayınlar.

### 5.2 Sohbet
```
A --- CHAT {text, to:null} ---> S --- CHAT {text, to:null, from:A, ts} ---> herkes (A dahil)
A --- CHAT {text, to:"B"} ----> S --- CHAT {..., from:A}               ---> B ve A
                                  (B yoksa)  ERROR {UNKNOWN_USER}       ---> A
```
Sunucu mesajı gönderene de geri yollar: böylece herkesin ekranında aynı zaman damgası ve sıra görünür.

### 5.3 Heartbeat
- Client her `HEARTBEAT_INTERVAL = 5 s`'de `PING` gönderir, sunucu `PONG` döner. PING→PONG süresi RTT ölçümüdür (`avg_rtt_ms`).
- Herhangi bir paket gelmesi "canlılık" sayılır. `CONNECTION_TIMEOUT = 15 s` boyunca hiçbir paket gelmezse taraf bağlantıyı ölü kabul eder.
- Sunucu ölü client'ı listeden çıkarır (`CLIENT_LEFT reason=timeout`) ve `USER_LIST` yayınlar.

### 5.4 Dosya transferi
```
A --- FILE_START {to:B, size, total_chunks, checksum} ---> S ---> B   (S "from" ekler)
A --- FILE_CHUNK (0) ------------------------------------> S ---> B
A --- FILE_CHUNK (1..n-1) -------------------------------> S ---> B
A --- FILE_END ------------------------------------------> S ---> B   B: parça sayısı + CRC32 kontrolü → kaydet
```
- Sunucu dosyayı **saklamaz**, yalnızca iletir (relay). `to` boş olamaz (dosya herkese gönderilmez).
- **Yönlendirme:** Sunucu `FILE_START`'ta `transfer_id → (gönderen, alıcı)` kaydını tutar; `FILE_CHUNK` ve `FILE_END`'i bu kayda göre alıcıya iletir. `transfer_id`'nin üst 16 biti göndericinin `client_id`'sine eşit değilse paket reddedilir (`ERROR FILE_REJECTED`; başkasının transferini ele geçirmeyi önler). Kayıt `FILE_END`'de, gönderen ya da alıcı ayrılınca silinir. Kayıtsız `transfer_id` için gelen `FILE_CHUNK`/`FILE_END` sessizce atılır.
- **Gönderen ayrılırsa (v1.1):** Transfer ortasında gönderenin bağlantısı koparsa ya da gönderen BYE yollarsa sunucu alıcıya, gönderen adına **erken bir `FILE_END`** yollar. Alıcının `FileReceiver`'ı parça sayısı tutmadığı için transferi `FILE_FAILED (missing_chunks)` ile bitirir ve `.part` dosyasını siler; sunucu aksi hâlde alıcıyı sonsuza kadar bekletirdi.
- **Alıcı ayrılırsa (v1.1):** Sunucu, kaydı olan her gönderene **bir kez** `ERROR {code: UNKNOWN_USER, transfer_id}` yollar. İstemci o yüklemeyi durdurur ve `FILE_FAILED (recipient_left)` yayınlar; böylece gönderen, sunucunun kalan parçaları sessizce attığı bir transferi "tamamlandı" sanmaz.
- `size > MAX_FILE_SIZE` ise gönderen hiç başlamaz (`ValidationError`).
- Alıcı dosya adını `Path(filename).name` ile temizler (dizin saldırısı önlemi).
- CRC uyuşmazlığı veya eksik parça → dosya yazılmaz, `FILE_FAILED`.

### 5.5 Kapatma
- Düzgün kapatma: `BYE {reason}` gönder → soketi kapat.
- Sunucu kapanırken herkese `BYE {server_shutdown}` gönderir.
- Beklenmedik kopma (`ConnectionResetError`, `recv == b""`, timeout): istisna yakalanır, olay yayınlanır, program **çökmez**. Client `auto_reconnect=True` ise `RECONNECT_DELAYS` ile yeniden dener.

## 6. Güvenilir UDP (Go-Back-N)

TCP modunda TCP zaten güvenilirlik sağlar; uygulama seviyesinde **ACK kullanılmaz**. UDP modunda güvenilirliği `ReliableUdpTransport` sağlar:

**Gönderici**
- `next_seq` 1'den başlar. Her veri paketi (`ACK` hariç her tip) `seq = next_seq`, `flags |= ACK_REQUIRED` alır, `next_seq += 1`.
- En fazla `window_size` (varsayılan 4; 1 = Stop-and-Wait) adet ACK'lenmemiş paket olabilir. Pencere doluysa `send()` bekler.
- `base` = ACK'lenmemiş en eski paket. Zamanlayıcı `base` için çalışır.
- `ACK(ack=n)` gelince `n`'e kadar (dahil) bütün paketler onaylanmış sayılır (cumulative). `base = n + 1`.
- `RETRANSMIT_TIMEOUT = 0.5 s` dolarsa pencerenin **tamamı** yeniden gönderilir (`flags |= RETRANSMISSION`), `retransmissions` artar, `PACKET_RETRANSMITTED` yayınlanır.
- Aynı paket için `MAX_RETRIES = 8` aşılırsa → bağlantı kapatılır, `TransportTimeoutError`.
  - Hata **`send()`** çağrısından `TransportTimeoutError` olarak gelir. Bağlantı kapandığı için **`receive()`** `ConnectionClosedError` fırlatır: `receive()` içindeki `TransportTimeoutError` "süre doldu, döngüye devam" demektir (bkz. §7.1), ölü bir bağlantıda döngüyü bitirmez.

**Alıcı**
- `expected_seq` 1'den başlar.
- `seq == expected_seq` → paket kabul edilir, üst katmana verilir, `expected_seq += 1`.
- Diğer her durumda (sıra dışı veya tekrar) paket **atılır**; tekrar ise `duplicates_received` artar.
- Her veri paketinden sonra `ACK(ack = expected_seq - 1)` gönderilir.

**Kayıp simülasyonu**
- `LossSimulator`, `sendto()` çağrısından hemen önce uygulanır (hem veri hem ACK paketlerine).
- Atılan paket `packets_dropped_simulated` sayacını artırır ve `PACKET_DROPPED` olayı yayınlanır.

**Sunucu tarafı (demultiplexing)**
- Tek UDP soketi, bir `udp-demux` thread'i. Her datagram kaynak adresine `(ip, port)` göre ilgili client'ın transport'una yönlendirilir.
- Tanınmayan adresten gelen ilk paket `HELLO` ise yeni bir `ReliableUdpTransport` oluşturulur ve `accept()` onu döndürür; değilse atılır.

## 7. Hata kodları

"Python hatası" sütunu, `transport.receive()` / `Packet.decode()` çağıran kodun **hangi exception'ı yakalayacağını** gösterir. `—` olan satırlar paket ayrıştırma hatası değil, sunucunun kendi kuralıdır (exception yok; sunucu doğrudan `ERROR` paketi üretir).

| Kod | Ne zaman | Python hatası | Sunucu ne yapar |
|---|---|---|---|
| `BAD_CHECKSUM` | Checksum tutmadı | `BadChecksumError` — **TCP transport'u içinde yakalanır**, `receive()` fırlatmaz: paket atılır, `checksum_errors` artar, `PACKET_CORRUPTED` yayınlanır | Paketi atar, bağlantı açık kalır |
| `MALFORMED_PACKET` | Magic/uzunluk/tip/JSON hatalı | `MalformedPacketError` (`receive()`, `Packet.decode()` veya `json_payload()`) | Hata bildirir; aynı client'tan `MAX_CONSECUTIVE_MALFORMED` (5) kez üst üste → kapatır. TCP'de başlık bozuksa akış hizalanamaz, bu yüzden pratikte kapatmak en güvenlisi |
| `VERSION_MISMATCH` | Farklı protokol sürümü | `VersionMismatchError` (`receive()`) | Hata bildirir, kapatır |
| `NOT_AUTHENTICATED` | Giriş (HELLO + AUTH_RESPONSE) bitmeden başka paket | — | Hata bildirir, kapatır |
| `AUTH_FAILED` | Yanlış şifre veya olmayan kullanıcı (ikisi aynı cevap) | — | Hata bildirir, kapatır, panele raporlar |
| `ACCOUNT_LOCKED` | Üst üste `MAX_LOGIN_FAILURES` (5) yanlış şifre; `LOCKOUT_SECONDS` (60) boyunca | — | Hata bildirir, kapatır |
| `PERMISSION_DENIED` | Rol bu isteğe izin vermiyor (viewer CHAT/FILE_START, admin olmayan ADMIN) | — | Yalnızca hata bildirir (dosyada `transfer_id` ile) |
| `INVALID_USERNAME` | Kural dışı kullanıcı adı | — (`ValidationError` yalnızca client tarafındaki girdi kontrolünde) | Hata bildirir, kapatır |
| `USERNAME_TAKEN` | Ad kullanımda | — | Hata bildirir, kapatır |
| `UNKNOWN_USER` | `to` kullanıcısı yok | — | Yalnızca hata bildirir |
| `PAYLOAD_TOO_LARGE` | `length > MAX_PAYLOAD_SIZE` | `PayloadTooLargeError` (`receive()` başlıkta yakalar, payload'u okumaz; `send()` ve `encode()` da fırlatır) | Hata bildirir, kapatır (TCP akışı artık güvenilmez) |
| `SERVER_FULL` | `MAX_CLIENTS` doldu | — | Hata bildirir, kapatır |
| `FILE_REJECTED` | Dosya kurallara uymuyor | — | Yalnızca hata bildirir |
| `INTERNAL_ERROR` | Beklenmeyen sunucu hatası | herhangi biri | Loglar, hata bildirir |

### 7.1 Bağlantı durumu hataları (`receive()` / `send()`)
Bunlar protokol hatası değil, **bağlantı durumudur**; `ERROR` paketine karşılık gelmezler.

| Python hatası | Anlamı | Ne yapılır |
|---|---|---|
| `TransportTimeoutError` | `receive(timeout)` süresinde tam paket gelmedi | Hata değil; döngüye devam et, `CONNECTION_TIMEOUT` kontrolünü yap. Yarım gelen byte'lar kaybolmaz |
| `ConnectionClosedError` | Karşı taraf kapattı, bağlantı koptu veya `close()` çağrıldı | Client'ı listeden çıkar (`CLIENT_LEFT`) / yeniden bağlan |

## 8. Güvenlik (Kurose & Ross, Bölüm 8)

Kodda: `common/security.py` (anahtarlar, kanal), `server/accounts.py` (hesaplar), `server/server.py` (rol kontrolü).

### 8.1 Kimlik doğrulama: nonce ile challenge-response (ap4.0)
- Sunucu şifreyi **saklamaz**: hesap başına rastgele `salt` ve `K = PBKDF2-HMAC-SHA256(şifre, salt, iterations)` saklar (`accounts.json`, git'e girmez).
- HELLO'ya cevap olarak sunucu her girişte yeni bir `nonce` (16 B) gönderir. Client aynı `K`'yi hesaplar ve `proof = HMAC-SHA256(K, "socketlink-auth|" + kullanıcı_adı + nonce + client_nonce)` yollar.
- Şifre ağda hiç geçmez; kaydedilmiş bir `proof` yeni nonce ile işe yaramaz (playback saldırısı, slayt 8-36).
- Olmayan kullanıcıya da sahte ama sabit bir salt ile challenge gönderilir ve cevap yine `AUTH_FAILED` olur: dışarıdan hangi kullanıcı adlarının var olduğu anlaşılmaz.
- 5 yanlış şifreden sonra hesap 60 s kilitlenir (`ACCOUNT_LOCKED`); her başarısız giriş sunucu panelinde `AUTH_FAILED` olarak görünür.

### 8.2 Gizlilik ve mesaj bütünlüğü: güvenli kanal
- Oturum anahtarları `HMAC(K, etiket + nonce + client_nonce)` ile türetilir: her yön için bir AES anahtarı ve bir MAC anahtarı (client→server ve server→client ayrı; yansıtma saldırısı olmaz).
- WELCOME dahil girişten sonraki **her paket** korunur; başlıkta `ENCRYPTED` biti set edilir, payload:
  ```
  | sayaç 8B | AES-256-CTR şifreli metin | etiket 16B |    etiket = HMAC-SHA256(mac_key, type + sayaç + şifreli_metin)[:16]
  ```
- Alıcı önce etiketi (sabit zamanlı karşılaştırma), sonra sayacın büyüdüğünü kontrol eder, sonra çözer. Etiketi tutmayan, sayacı eski (tekrar oynatılmış) veya korumasız gelen paket **atılır**: `security_errors` artar, `PACKET_CORRUPTED {reason: "integrity"}` yayınlanır, bağlantı açık kalır.
- CRC32 (§2.1) yine durur ve gürültüyü yakalar; HMAC ise kasıtlı değişikliği yakalar (CRC32'yi değiştiren kişi yeniden hesaplayabilir, slayt 8-48; HMAC'i anahtarsız hesaplayamaz).
- WELCOME'u açabilen client, sunucunun da `K`'yi bildiğini anlar: sunucu da doğrulanmış olur (karşılıklı kimlik doğrulama). Açamazsa bağlantıyı keser.
- Güvenli kanal bir `Transport` dekoratörüdür (`SecureTransport`): TCP veya güvenilir UDP'nin üstünde çalışır; Go-Back-N ve çerçeveleme değişmez.

### 8.3 Erişim kontrolü: roller
| Rol | Okur (CHAT, dosya alır) | CHAT gönderir | Dosya gönderir | Kullanıcı atar (`ADMIN kick`) |
|---|---|---|---|---|
| `admin` | ✓ | ✓ | ✓ | ✓ |
| `user` | ✓ | ✓ | ✓ | — |
| `viewer` | ✓ | — | — | — |

- Kontrolü **sunucu** yapar; client arayüzü yalnızca izin verilmeyen düğmeleri kapatır. İzinsiz istek → `ERROR PERMISSION_DENIED`.
- Hesap ve rol yönetimi: sunucu panelindeki **Accounts...** penceresi veya `python -m socketlink.server.accounts add <ad> --role admin`.

### 8.4 Sınırlar (bilerek kapsam dışı)
- `K` sunucu dosyasında durur; dosyayı çalan biri o hesapla giriş yapabilir (SCRAM gibi protokoller bunu da çözer). Dosya yalnızca sunucu bilgisayarında tutulmalı.
- Sunucu mesajları aktarırken çözer ve alıcının anahtarıyla yeniden şifreler (hop-by-hop); uçtan uca şifreleme değildir.
- Başlık (tip, seq, uzunluk) şifrelenmez, yalnızca tip HMAC ile korunur.

## 9. Değişiklik geçmişi

| Sürüm | Tarih | Kim | Değişiklik |
|---|---|---|---|
| v1-draft | 2026-10-17 | Sude | İlk taslak |
| v1-draft | 2026-10-19 | Sude | §4: BYE nedenleri için `ByeReason` enum'u (`constants.py`), değerler aynı |
| v1-draft | 2026-10-19 | Sude | §7: her hata kodu için "Python hatası" sütunu, §7.1 bağlantı durumu hataları eklendi (davranış değişmedi) |
| v1.0 | 2026-10-20 | Sude | Dondurulmuş. İçerik v1-draft ile aynı; kod ile belge tutarlılığı kontrol edildi (tip numaraları, sabitler, alan adları, hata kodları) |
| v1.0.1 | 2026-10-20 | Sude | Açıklama eklendi, davranış değişmedi: §6 `MAX_RETRIES` aşımında `send()` / `receive()` hataları, §7 `MAX_CONSECUTIVE_MALFORMED` sabiti |
| v1.0.2 | 2026-10-21 | Sude | §4.1: `transfer_id` sunucu genelinde benzersiz, `(client_id << 16) \| sayaç`; §5.4: sunucu yönlendirme kuralı. Paket formatı ve alan adları değişmedi |
| v1.2 | 2026-12-15 | Yiğit | Güvenlik (§8): `AUTH_CHALLENGE` (13), `AUTH_RESPONSE` (14), `ADMIN` (15); `ENCRYPTED` bayrağı; WELCOME/USER_LIST'e roller; `AUTH_FAILED`, `ACCOUNT_LOCKED`, `PERMISSION_DENIED`. Başlık formatı aynı, ama giriş artık zorunlu: eski client'lar bağlanamaz |
| v1.1 | 2026-10-23 | Sude | Geriye uyumlu ek (paket formatı aynı; eski alıcılar yeni alanı yok sayar, §4.1): `ERROR` payload'ına opsiyonel `transfer_id`; §5.4: gönderen ayrılınca alıcıya erken `FILE_END`, alıcı ayrılınca göndericiye `ERROR UNKNOWN_USER + transfer_id`. Yusuf'un #44 review'ünde Hamit'in bulduğu iki boşluk |
