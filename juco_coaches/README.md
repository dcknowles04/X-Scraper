# California JUCO head baseball coach contacts

Builds a list of every CCCAA (3C2A) baseball program, then visits each
college's athletics site for the head baseball coach's name and email.

## Quickest route: the 3C2A directory PDF

The CCCAA publishes a yearly directory PDF. It lists every member college's
head coaches by sport, with phone numbers and emails. This repo already
includes the results from the 2024-25 edition:

- `coaches_directory.csv`: 88 baseball programs. 85 have the head coach's
  email; for 3 the directory gives no email, so the row falls back to the
  athletic director's email. Every email is exactly as printed in the PDF.
  `source_url` points to the PDF page it came from.
- `programs.csv`: college, conference and athletics site, taken from the same
  pages.

The directory is from November 2024, so some coaches will have changed. To
check against the colleges' current websites, run the scraper's coaches step
(below) on this `programs.csv`. You can skip the programs step.

To redo this from a newer directory PDF (needs `brew install poppler`):

```bash
python directory_pdf.py path/to/3C2A_Directory.pdf
```

The directory gives one conference per college. For colleges in Coast or
Western State, `notes` says that baseball splits these into North and South.

## Run it

Run from your own computer, not a cloud server: the CCCAA site and the
`*.prestosports.com` college sites block cloud servers entirely. The CCCAA site
can refuse the script on a home connection too. If it does, see
"If the CCCAA site refuses the script" below.

```bash
cd juco_coaches
pip install -r requirements.txt
```

**Step 1: program list.** Writes `programs.csv` (college, conference,
athletics_url, cccaa_team_url). Check it before step 2. Fix or fill in any
`athletics_url` by hand; step 2 reads whatever is in the file.

```bash
python scraper.py programs
```

### If the CCCAA site refuses the script

If step 1 stops with an HTTP 403 or a "blocked" message, the site is refusing
scripted requests. Save the pages from your browser and build the list from
those files instead:

1. Make a folder: `mkdir saved`
2. In your browser, open https://cccaa.prestosports.com/sports/bsb/index and
   go to each page below. Save each one with **File > Save Page As…**, format
   **Web Page, HTML Only** (Safari: **Page Source**), into `juco_coaches/saved/`.
   - **Standings**: this gives each team's conference. If standings are split
     by conference, save each conference's page.
   - **All Teams**
   - **About > Member Institutions**: this gives the colleges' website links.
3. Run:

   ```bash
   python scraper.py programs --saved-pages saved
   ```

Any team still missing an `athletics_url` is listed at the end. Fill those in
by hand in programs.csv.

**Step 2: coaches.** Reads `programs.csv` and writes `coaches.csv`.

```bash
python scraper.py coaches
```

Columns: `college, conference, head_coach, email, phone, source_url, status, notes`

| status | meaning |
| --- | --- |
| found | head coach email appears on `source_url` |
| fallback | no head coach email listed. `email` is the athletic director's and `phone` is the main athletics line; `notes` says which is which. `head_coach` still holds the name if the coach was listed without an email. |
| not_found | nothing usable. Look these up by hand. The list is printed at the end and logged in `scrape.log` as `NOT FOUND`. |

Other options:

- `--only "Fresno"` runs one college and prints the row without writing coaches.csv
- `--refresh` ignores the cache
- `-v` turns on verbose output

## How it behaves

- **Politeness.** It checks robots.txt for every host, waits 1–2 s between
  requests, sends a descriptive User-Agent, and retries a failed request once.
- **Cache.** Every page is cached in `cache/`, so a rerun only fetches what is
  missing. Delete the folder or pass `--refresh` to start over.
- **Search order per college:**
  1. baseball coaches pages linked from the home page
  2. the usual coaches paths (`/sports/bsb/coaches/index`, `/sports/baseball/coaches`)
  3. the baseball roster page
  4. the staff directory (links named "Staff Directory", then
     `/information/directory/index`, `/staff-directory`, and similar)

  On a directory page, only a "Head Coach" under a Baseball heading counts.
  If the coach's row has no email, it follows the coach's bio link.
- **Emails are never guessed.** They come only from what is on the page:
  mailto links, addresses in the text, `name [at] school [dot] edu`,
  Cloudflare-protected addresses, and Sidearm's split-script addresses.

## Tests

```bash
python -m pytest test_scraper.py
```

The tests run offline against sample PrestoSports/Sidearm-style HTML.
