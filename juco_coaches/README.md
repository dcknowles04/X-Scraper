# California JUCO head baseball coach contacts

Builds a list of every CCCAA (3C2A) baseball program, then visits each
college's athletics site for the head baseball coach's name and email.

## Run it

Run from a home or office internet connection. The CCCAA site and the
`*.prestosports.com` college sites block cloud/datacenter IP addresses
(Cloudflare "Sorry, you have been blocked").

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
