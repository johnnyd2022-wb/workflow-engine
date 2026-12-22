# Whistlebird Cold Call List — Coverage Log

Source of truth for which regions/suburbs/segments already have a contractor call-list
sheet, so **call-list-builder** doesn't regenerate or duplicate work already handed out.
Cross-check against Drive (`search_files`, title contains 'Whistlebird Cold Call List')
before trusting this as fully current — a sheet published outside this skill won't be
logged here until someone adds the row.

Standing exclusion: Wellington region is out of scope for this list — it's the existing
home market (see `context/whistlebird.md`), not a cold-call expansion target. Revisit if
that changes.

| Date | Region | Segment | Rows | Priority split | Sheet link | Notes |
|---|---|---|---|---|---|---|
| 2026-09-13 | Auckland | Bottle stores / specialty liquor | 80 | High 36 / Medium 39 / Low 5 | https://docs.google.com/spreadsheets/d/1AsRDS1oInwx-OGuSX71JZ2Kzj4ro5XF46m8EIOvodDE/edit | 7 rows blank phone (unverified, not guessed); 1 row (Liquorland Parnell) flagged — possible closed/moved listing |
| 2026-09-13 | Auckland | Bars / on-premise | 20 | High 15 / Medium 5 | https://docs.google.com/spreadsheets/d/1vh1Adhs5k1tdg50pZHYqqWYhFLrSRrfqVoVxQQTfitg/edit | 1 row blank phone (Caretaker — email only); De Fontein (Mission Bay) operating status unconfirmed |
| 2026-10-12 | NZ-wide ex Auckland + Wellington (Otago 17, Canterbury 15, Waikato 10, Bay of Plenty 7, Manawatu 1) | Bottle stores, top 50 by area income | 50 | High 31 / Medium 19 | https://docs.google.com/spreadsheets/d/10_70mq37Fm4rW8ggSpl59DXJroKMvsN-Wz2VNHdA4gk/edit | Founder brief: higher-demographic stores nationwide, no Big Barrel. Ranked by 2023 Census median household income averaged over census areas within 1.5 km of the store (rank + figure in Notes; rows are in rank order, not the script's suburb sort). Sourced only from Liquorland, Super Liquor, Bottle-O, Liquor Centre and Betty's store lists, so independents are thin. 2 rows blank phone: Pokeno Liquor (unverified), Liquorland Cromwell (store finder says email only). Near misses not on the sheet: Liquorland Carlton (Merivale), Thirsty Liquor Huntsbury |
| 2026-10-12 | Auckland top 50 + rest of NZ top 50 (two tabs) | Bottle stores, by area income | 100 | Auckland: High 50. Rest of NZ: High 31 / Medium 19 | https://docs.google.com/spreadsheets/d/1YP_aSi2ZUl356GBMpgAHbVyB71pPbhIGZ4PSTFaGXMw/edit | The working sheet for 13 Oct calls. Each tab ranked separately by 2023 Census household income within 1.5 km. Auckland tab: 23 of 50 rows are also on the Auckland 80 sheet (flagged in Notes; the 5 stores already contacted there were left out). Rest of NZ tab is the same 50 as the row above. Blank phones: Glengarry Westmere, Liquor Centre Grey Lynn, Pokeno Liquor, Liquorland Cromwell (email only). Two-tab upload works as Excel 2003 XML via `textContent` + `contentMimeType: application/vnd.ms-excel`; 100 rows went through in one call |
| 2026-10-28 | Auckland 103; Canterbury 97; Waikato + Bay of Plenty 100 | Bottle stores / specialty retail — email tracking campaign | 300 unique published emails | Affluent proxy 61 / other demographic 239; 39 initially qualified (Auckland 33, Canterbury 3, Waikato/BOP 3); threshold NZ$116,400 | https://docs.google.com/spreadsheets/d/1oGOrnEY2RtDnfcLWpBpElvv_15oXqZVWW2yKGgCgIAE/edit?usp=drivesdk | Founder approved regions and 300-email brief. Three Canterbury slots shifted to Auckland after no verified email was found for further candidates; no guessed Bottle-O addresses. All 300 have phones. 27 prior-contact holds; 3 source-review holds. A/B/C 100 each across research pool, 13 each among initially qualified; actual subject texts pending Setup!B2:B4. 300 affluent prospect target NOT met; mixed-income records remain held. The campaign report is on the founder's machine, not in this repo. |

## Not yet covered

- **Bars / on-premise:** everywhere except Auckland.
- **Bottle stores:** no sheet for any region outside Auckland, Canterbury, Waikato, Bay of
  Plenty, Otago, Manawatu and the excluded Wellington. Manawatu has only one store.
- **Bottle stores, partly covered:** Otago (17 stores) has had only the area-income ranking,
  drawn from chain store lists, so independents are thin. It wasn't in the 28 October campaign.

Candidates to check next: bars in Queenstown/Wanaka and Christchurch, then Nelson/Tasman for
both segments. Verify with a fresh search and the table above before committing.
