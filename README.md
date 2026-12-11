# codebuddy-pool

Pool akun CodeBuddy dengan rotasi, keepalive, dan front door OpenAI-compatible.
Semua modul sudah dites — 210 assertion, 0 gagal, termasuk probe live ke upstream.

```
src/
  endpoints.py      Realm INTL/CN, path, header, klasifikasi error
  jwtutil.py        decode JWT, identitas akun, TTL, same_account()
  refresh.py        POST /v2/plugin/auth/token/refresh + retry + rotasi
  store.py          satu file per akun, atomic write, mode 0600
  pool.py           seleksi, cooldown, failover, ensure_fresh
  chat.py           POST /v2/chat/completions + fold SSE
  orchestrator.py   pick → refresh → call → failover (inti)
  keepalive.py      refresh harian + expiry sweep
server.py           /v1/chat/completions OpenAI-compatible
cli.py              add / list / refresh / chat / probe / serve
tests/              7 suite, 210 assertion
```

## Kenapa GitHub cuma dipakai sekali

Cookie GitHub → OAuth → `access_token` + `refresh_token`. Setelah token ditukar,
GitHub tidak pernah ditanya lagi. Yang disimpan adalah `uid` + `refresh_token`.
Sweep GitHub **tidak** mematikan token CodeBuddy — yang mematikan cuma:

1. refresh_token kedaluwarsa (~30 hari) → dicegah keepalive harian
2. CodeBuddy sendiri men-ban akun → tidak bisa dicegah
3. kredit habis → bukan mati, cuma tidak bisa chat

## Fakta endpoint (terverifikasi probe 2026-12-11)

| Realm | Host | Path |
|---|---|---|
| INTL | `www.codebuddy.ai` | `/v2/plugin/auth/token/refresh`, `/v2/chat/completions` |
| CN | `wb.tencentbuddy.com` (primary), `copilot.tencent.com` (failover) | sama |

- Path **`/v2/`**, bukan `/v1/`.
- Upstream hanya menerima `stream: true` — non-stream dibalikin 400.
- Header wajib: `Authorization: Bearer`, `X-Product: SaaS`, `X-Domain`,
  `X-User-Id`, `x-codebuddy-request: 1`.
- Refresh memakai `X-Refresh-Token`, `X-Auth-Refresh-Source: plugin`.
- Refresh **merotasi** refresh token — kalau yang baru dibuang, akun mati.
- Sesi Keycloak yang dicabut balas `12153` / `Offline user session not found`
  → terminal, jangan retry, tandai disabled.

## Aturan failover (dari perilaku upstream nyata)

| Kejadian | Aksi | Cooldown |
|---|---|---|
| 401 / 403 | pindah akun | 60 detik |
| 429 quota | pindah akun | 5 menit |
| 5xx / network | retry akun sama sekali, lalu pindah | — (tidak di-cooldown) |
| 12153 session dead | disable permanen | — |

5xx **tidak** men-cooldown: gangguan jaringan mengenai semua akun sekaligus,
men-cooldown semuanya mengubah blip 1 detik jadi outage 5 menit.

## Pakai

```bash
# import kredensial (dari hasil OAuth)
python3 cli.py add --json '{"access_token":"...","refresh_token":"...","realm":"intl"}'

# cek pool
python3 cli.py list

# refresh sekali (dry-run dulu kalau mau lihat siapa yang due)
python3 cli.py refresh --dry-run
python3 cli.py refresh

# tes end-to-end satu pesan
python3 cli.py chat "halo"

# probe endpoint tanpa kredensial
python3 cli.py probe

# jalan sebagai endpoint OpenAI-compatible
python3 cli.py serve --port 8791
```

`serve` menulis `<state>/server.key` (mode 0600) pada run pertama. Klien mengirim
`Authorization: Bearer <key>`. Key kosong = auth dimatikan (khusus loopback).

## Sambung ke 9router

Tambah upstream baru di 9Router:

```
base_url  http://127.0.0.1:8791/v1
api_key   <isi server.key>
model     deepseek-v4-flash
```

Lalu tambahkan prefix node di 9Router yang menunjuk upstream itu.

## Keepalive harian (cron)

```cron
0 22 * * * cd /home/azka/codebuddy-pool && /usr/bin/python3 cli.py refresh >> logs/keepalive.log 2>&1
```

Alasan: upstream membunuh offline session Keycloak secara berkala. Menyentuh
setiap kredensial sekali sehari menjaga sesi tetap hidup, sama seperti klien asli.

## Test

```bash
./run_tests.sh              # semua suite
SKIP_LIVE=1 ./run_tests.sh  # tanpa jaringan
```

| Suite | Assertion |
|---|---|
| test_refresh | 45 |
| test_store_pool | 43 |
| test_chat | 34 |
| test_orchestrator | 26 |
| test_server | 26 |
| test_keepalive | 22 |
| test_live_probe | 14 |
| **total** | **210** |

## Yang tidak dilakukan

Modul ini **tidak** membuat akun. Registrasi akun GitHub + OAuth adalah jalur
terpisah; modul ini mulai dari titik token sudah di tangan. Kalau akun datang
dari pihak ketiga, umur pakainya bergantung pada apakah upstream mencabut sesi —
keepalive memperpanjang, tapi tidak menjamin.
