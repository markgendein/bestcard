# Which Card? — Session & Architecture Notes (`agents.md`)

## Purpose & Goal
Build a fast, low-friction household credit card rewards lookup tool for **Mark** and **Yael** usable across **Windows** (Edge/Chrome), **Android** (Chrome), and **iPhone** (Safari) without fighting chat UIs or unreliable assistant memory.

- **Primary UX:** Say or type where you are shopping (or tap a category pill) and immediately see the best card, earn rate, cardholder (**Mark** or **Yael**), runner-up, and relevant watch-outs/caps.
- **Data Ownership & Maintenance:** Keep household card data in a spreadsheet under Mark and Yael's control so Gemini can update it periodically when spend categories, quarterly bonuses, or cards change.

---

## Evolution & Key Decisions

1. **Replaced OneDrive + Copilot with Google Sheets + Custom PWA**
   - Private OneDrive URLs could not be read directly here, and Copilot repeatedly ignored instructions to consult the spreadsheet or required awkward navigation.
   - Migrated the 13-card portfolio, category rules, and merchant overrides into a Google Sheet shared between Mark and Yael so updates can be made directly to the sheet.

2. **Abandoned Google Apps Script Web App Due to Google Advanced Protection**
   - An initial Apps Script backend (`Code.gs` + `Index.html`) hit Google's **Advanced Protection Program** (`Error 400: policy_enforced`) on Mark's account because unverified personal OAuth scripts are blocked.
   - Rather than bypassing Advanced Protection or leaving Yael's account unprotected, we pivoted to a **Zero-OAuth Static PWA** hosted on **GitHub Pages** (`https://github.com/markgendein/bestcard` -> `https://markgendein.github.io/bestcard/`).

3. **Live Read-Only CSV Feeds + Local Caching**
   - Published the Google Sheet tabs as read-only CSVs (`Cards`, `Category_Rules`, `Merchant_Overrides`) so the static browser app fetches updates over HTTPS without OAuth prompts.
   - Added `localStorage` caching, built-in fallback data, and `AbortController` fetch timeouts so the UI never stays stuck on `Loading...` and still works with weak/spotty store cell signal.

4. **Voice Dictation & Optional Spoken Readout**
   - Added browser speech recognition (`SpeechRecognition` / `webkitSpeechRecognition`) with phrase cleanup (stripping conversational prefixes like *"which card should I use at..."*), interim feedback, graceful fallback to the device keyboard mic, and an optional **Voice Out** (`speechSynthesis`) toggle.

5. **All Cards Browse/Filter View & PWA Metadata**
   - Added a second view (**All Cards**) with text search and filter chips (`All`, `Mark`, `Yael`, `Costco OK`, `No FTF`, `$0 Fee`) to inspect card details, caps, fees, and acceptance notes.
   - Linked `manifest.webmanifest` and PNG icons (`icon-180.png`, `icon-192.png`, `icon-512.png`) for standalone app installation on Windows, Android, and iPhone.

6. **Merchant-to-Category Inference & Visible Category Badges**
   - When a query (such as *"Ralphs"*) is not explicitly in `Merchant_Overrides` or directly matched in `Category_Rules`, the lookup engine infers the merchant's spend category (e.g., supermarket/grocery -> **Groceries / Supermarkets**) before falling back to the general catch-all card.
   - Displays the resolved/inferred category clearly on the result card so Mark and Yael can see why a card was chosen or when a merchant fell back to general/uncategorized spend.

---

## Current Repository & Maintenance Workflow
- **Local Repo Path:** `C:\Users\mark\OneDrive\code\bestcard`
- **GitHub Repo:** `https://github.com/markgendein/bestcard`
- **Live URL:** `https://markgendein.github.io/bestcard/`
- **Day-to-Day Updates:** Update cards, quarterly rotating categories, or merchant overrides in the Google Sheet; the PWA reads the published CSV feeds on load/refresh without needing code changes for routine data edits.
- **App/Inference Updates:** Edit `index.html` (and `manifest.webmanifest` / icon files as needed), commit to `main`, and push to GitHub Pages.

---

## Suggested Next Steps
- Pin `https://markgendein.github.io/bestcard/` to your Android home screen and Yael's iPhone home screen, and test voice + inference on real local merchants.
- Add frequent local spots (such as *Valencia Car Wash*, *Ralphs*, and other neighborhood stops) to `Merchant_Overrides` in the Google Sheet or expand `MERCHANT_CATEGORY_CLUES` in `index.html` as edge cases come up.