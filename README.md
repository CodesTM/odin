# ODIN 1.0 — Homelab Master Agent & Orchestrator

Központi, 24/7-ben futó **Master Agent** az OpenMediaVault / RavenFlix szerveredhez — **Huginn** proaktív őrszemmel, **Muninn** SQLite memóriával, **RBAC Telegram bottal**, bővíthető **MCP Karmesterrel**, cserélhető **LLM aggyal** és saját **Web Command Centerrel**.

## Fő modulok

1. **Huginn (Proaktív Őrszem — 0 LLM függőség):**
   * 5 percenként ellenőrzi a megfigyelt konténereket; hiba esetén logot olvas, biztonságosan újraindít *(aktív Plex stream közben soha nem indítja újra a Plexet!)*, és riaszt Telegramon.
   * **04:15** Watchtower utóellenőrzés.
   * **12:00** Immich GitHub Release Notes őr *(breaking change figyelmeztetés!)*.
   * **20:00** Esti Executive Briefing Telegramon (szolgáltatások, konténerek, 7 napos tárhely-trend, figyelmeztetések).
2. **Muninn (Tartós SQLite Memória):**
   * Szabályok és preferenciák (`/remember`, `/memories`, `/forget` + Web UI).
   * Incidens-napló, napi tárhely-pillanatképek, chat előzmények, RBAC felhasználók.
3. **Telegram Bot (Long-Polling — 0 nyitott internetes port) + RBAC:**
   * **`ADMIN`:** teljes Odin vezérlés, AI chat, parancsok, `/grant <id> [név]`, `/revoke <id>`.
   * **`REQUESTER` (pl. családtagok):** **kizárólag** Seerr film/sorozat keresés és beküldés gombokkal (`auto_approve` vagy admin jóváhagyó gomb). Nulla hozzáférés a szerver-adatokhoz!
4. **Bővíthető MCP Karmester:**
   * Dinamikusan csatlakozik a `media-server`, `omv-deployer` és bármely extra Streamable HTTP MCP szerverhez (`EXTRA_MCP_SERVERS_JSON`).
5. **Cserélhető LLM „Agy”:**
   * Alapból **Google AI Studio Gemini API** (`gemini-2.5-flash`), de 1 sorral átállítható **OpenRouter / Groq / OpenAI / helyi Ollama** szolgáltatóra.
   * Ha az LLM ki van kapcsolva vagy elfogy a keret, a Huginn, az esti brief, a `/request` és a Web Command Center 100%-ban tovább fut!
6. **Odin Web Command Center (`http://<OMV-IP>:8200`):**
   * Élő áttekintő, tárhely, konténerek, webes chat, Muninn memória-szerkesztő, RBAC kezelő és incidens-napló.
