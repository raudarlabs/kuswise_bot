# Staging food entry

The adult Mini App and staging iOS client filter the account library on device.
Only explicit text analysis and recipe replies can spend AI quota. The picker
uses meal IDs scoped to the authenticated user or stable catalogue codes.
Mass and nutrition are recomputed on the server. A batch of up to six
items is written in one transaction, including daily totals and photos.

A dish saved as several foods carries `parts` (name, grams, kcal). `food_save`
accepts `parts`, one whole weight per food in the same order, instead of
resizing by `grams`; 0 leaves the food out. Totals follow the calories, as in
the meal editor. Clients that send only `grams` work as before.

History uses the latest 500 entries plus favourites. An exact group of
foods eaten within 45 minutes on at least two distinct days among the
previous 14 local calendar days qualifies within two hours of its usual
time. The score weights recency, proximity and the weekday/weekend split.
The last matching portions are editable. Suggestions are suppressed after
logging that meal type today, after explicit dismissal for this account,
and for alcoholic beer. Deletion/export follows diary_prefs.

## Data provenance

Each food_catalog.json entry holds Ukrainian and English names, search
aliases, kcal, protein, fat, carbohydrates, fibre and sugar per 100 g.
Zero in the last two columns can mean missing. Product source keys are stable.

* fdc + FoodData Central ID from USDA SR Legacy (April 2018 download,
  https://fdc.nal.usda.gov/download-datasets/). Nutrient fields 1008, 1003,
  1004, 1005, 1079 and 2000. Names translated for the picker.
* rud- + product slug from https://rud.ua/products/frozen-semis/ .
  Use the manufacturer's per-100-g values. Omit ambiguous variants.
* stella-ua and stella-free use approximate volume equivalents of the
  per-100-g entries below, assuming 1 g/ml. The picker prompts users to
  check the label. Country and ABV can change the values.
  https://silpo.ua/product/pyvo-stella-artois-z-b-64712
  https://silpo.ua/product/pyvo-stella-artois-svitle-bezalkogolne-911493

New products require a verified data source and a unique key.

## Extended search and label corrections (staging)

The bundled picker stays small. After 320 ms, authenticated adult searches
merge hits from two independently replaceable indexes, private labels and
confirmed product facts. Rebuild with PYTHONPATH=. python scripts/build_open_food.py
SR.zip food.parquet (pyarrow installed only in an offline build environment).
Use USDA SR Legacy April 2018 and the official openfoodfacts/product-database
food parquet from Hugging Face. The separate OFF derivative and attribution
are downloadable under /data/open-food.html. A 482 prefix is a search
heuristic, not evidence of country of origin. Compare releases using a
staging audit before replacing a snapshot. No government registry imported.

Private overrides win for the owner. Only explicit opt-ins can count. One
vote per account and barcode, two distinct photos within 90 days, matching
name, brand, unit and values. Unedited nutrition fields need a server receipt
valid for 30 minutes. Manual submissions and corrections to manufacturer
cards require separate review and do not auto-publish. No photos stored.
A new revision needs fresh votes. Published product facts are independent of
user votes. Re-saving privately withdraws a pending vote. Account deletion
removes that user's labels. Old diary entries are independent snapshots.
The label reader has its own daily allowance and the shared QA budget guard.
Only missing and incomplete valid codes are counted in product_gaps, without
account references. Rolling 30-day cleanup runs when another gap is recorded.

Removing a favourite in the portion sheet clears every favourite meal in
the displayed account library with the same catalogue ID or normalized
dish name. The request supplies only a meal ID. Matching and updates are
scoped to the authenticated account. Diary entries and nutrition remain.
History cards reflect whether any occurrence is marked as a favourite.

## Personal daily and meal nutrition

Adults can set manual protein, fat and carbohydrate daily targets under
profile goals. Energy is derived with 4/9/4. Targets are identical every day,
without a training bonus. Weight/goal updates leave manual values intact.
Reset clears the profile override and resumes automatic calculation.
The values belong to user_profiles and follow its export/deletion.

The meal editor accepts explicit portion nutrition with grams in one
meal_edit transaction. Saved meals update daily totals. Open drafts retain
the override when confirmed. Validation uses the existing 5000 kcal and
500 g per-macro meal bounds. These are numerical input limits. They do not
represent dietary recommendations. Ingredient energy is proportionally
adjusted, since the override describes the entire portion.

Meal review uses keyboard avoidance on iOS to keep its footer visible.
Browser tests simulate a reduced viewport; physical iPhone validation
remains part of the TestFlight check.
