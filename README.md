<div dir="rtl">

# <img src="https://raw.githubusercontent.com/yosef-chai/israel-transit/main/custom_components/israel_transit/brand/icon.png" alt="" width="40" height="40"> Israel Transit

[![GitHub Release][release-badge]][release]
[![Home Assistant][ha-badge]][ha]
[![Validate][validate-badge]][validate]
[![Tests][tests-badge]][tests]
[![License][license-badge]][license]

מתי האוטובוס מגיע, האם הוא מאחר ומתי לצאת מהבית. זמני התחבורה הציבורית בישראל, בתוך Home Assistant.

החבילה כוללת **אינטגרציה** עם חיישנים ואוטומציות, ו**כרטיס** ללוח המחוונים.

<p align="center">
  <img src="https://raw.githubusercontent.com/yosef-chai/israel-transit/main/docs/card.png" alt="הכרטיס: שישה קווים בתחנה המרכזית בירושלים, עם דקות להגעה, עיכובים ומתי לצאת, במצב בהיר ובמצב כהה" width="520">
</p>

## תוכן העניינים

[מה מקבלים](#מה-מקבלים) · [התקנה](#התקנה) · [הגדרה](#הגדרה) · [הכרטיס](#הכרטיס) · [חיישנים](#חיישנים) · [אוטומציות](#אוטומציות) · [עדכון הנתונים](#עדכון-הנתונים) · [מגבלות](#מגבלות-ידועות) · [פתרון תקלות](#פתרון-תקלות) · [הסרה](#הסרה)

## מה מקבלים

- **זמן אמת ועיכובים**, וסימון ברור כשהזמן משוער או לפי לוח הזמנים בלבד.
- **כל 35 אלף התחנות בארץ.** מחפשים לפי שם, עיר, רחוב או קוד, או בוחרים מהתחנות הקרובות לבית. תחנה חדשה עובדת מיד.
- **מתי לצאת מהבית**, לפי זמן ההליכה שלך לתחנה.
- **התראה לטלפון** כשהקו 5 דקות או 2 תחנות מכאן.
- **מפה** של מסלול הקו ושל הרכבים שבדרך.
- **לילה, שבת וחג:** מתי השירות חוזר, במקום לוח ריק.
- **עוזר קולי** עם מודל שפה שעונה על "מתי הקו הבא לתל אביב?".

| סוג | זמן אמת | לוח זמנים |
| --- | :---: | :---: |
| אוטובוסים ומוניות שירות | ✓ | ✓ |
| רכבת ישראל | ✓ | ✓ |
| רכבת קלה (ירושלים, גוש דן) | - | ✓ |
| רכבלית חיפה והכרמלית | - | ✓ |

## התקנה

דרוש Home Assistant ‏2026.7 ומעלה.

<!-- ha-marketplace:exclude-start -->

### דרך ה-Marketplace או HACS (מומלץ)

[![Open your Home Assistant instance and open a repository in the Marketplace.][my-marketplace-badge]][my-marketplace]

1. לוחצים על הכפתור ומאשרים את הוספת המאגר.
2. לוחצים **Install** (ב-HACS: **Download**).
3. אם ההתקנה נעשתה דרך HACS, מפעילים מחדש את Home Assistant.

ה-Marketplace מובנה ב-Home Assistant מגרסה 2026.11. בגרסאות קודמות אותו כפתור פותח את HACS.

### התקנה ידנית

1. מורידים את **Source code (zip)** מ[הגרסה האחרונה][release].
2. מעתיקים את התיקייה `custom_components/israel_transit` אל `config/custom_components/`.
3. מפעילים מחדש את Home Assistant.

<!-- ha-marketplace:exclude-end -->

## הגדרה

[![Open your Home Assistant instance and start setting up a new integration.][my-flow-badge]][my-flow]

1. לוחצים על הכפתור, או נכנסים ל**הגדרות ← מכשירים ושירותים ← הוספת שילוב ← Israel Transit**, ומאשרים.
2. בעמוד של Israel Transit לוחצים **הוספת תחנה** ובוחרים תחנה. אפשר להוסיף כמה שרוצים.

בפעם הראשונה יורד לוח הזמנים של משרד התחבורה (כ-170MB), ונבנה ממנו קובץ מקומי. זה לוקח כמה דקות, ומסך התקדמות מוצג עד הסוף.

את ההגדרות של כל תחנה משנים ב-**⋮ ← הגדרה מחדש**:

| אפשרות | ברירת מחדל | הסבר |
| --- | --- | --- |
| כיווני נסיעה במעקב | - | בוחרים קו לפי יעד. אפשר לבחור שני כיוונים של אותו קו ולקבל חיישן נפרד לכל כיוון. |
| קווים במעקב (כל הכיוונים) | - | לכל קו שנבחר נוצר חיישן אחד לכל הכיוונים יחד. |
| תדירות עדכון | ‏60 שניות | לפחות 30. |
| זמן הליכה לתחנה | ‏0 | דקות מהבית. מוסיף חיישני "לצאת עד". ‏0 מכבה. |
| תחנת יעד ברכבת | - | רק בתחנות רכבת. דרושה כדי לקבל רציף. |

## הכרטיס

בעורך הלוח מוסיפים כרטיס **Israel Transit**, בוחרים תחנה וקווים, וזהו. הכול מוגדר בעורך החזותי, בלי YAML.

לחיצה על שורה פותחת את מסלול הקו ואת כפתורי ההתראה, ולחיצה על הכותרת פותחת את פרטי התחנה.

כל האפשרויות: **[מדריך הכרטיס][docs-card]**.

## חיישנים

| חיישן | מה הוא מראה |
| --- | --- |
| `sensor.<stop>_next_arrival` | שעת ההגעה הקרובה בתחנה. |
| `sensor.<stop>_line_<line>_next_arrival` | שעת ההגעה הקרובה של קו במעקב. |
| `sensor.<stop>_upcoming_arrivals` | מספר ההגעות. הרשימה המלאה במאפיין `arrivals`. |
| `sensor.<stop>_leave_by` | מתי לצאת מהבית. גם לכל קו או כיוון במעקב. |

כדי לפצל קו קיים לפי כיוון, פותחים את הגדרות התחנה ובוחרים את היעדים הרצויים ב״כיווני נסיעה במעקב״. אפשר להשאיר את הקו גם ב״קווים במעקב״ כדי לשמור על החיישן הקיים ועל האוטומציות שמשתמשות בו.

## אוטומציות

בעורך האוטומציות בוחרים את המכשיר של התחנה:

| סוג | מה יש |
| --- | --- |
| **טריגרים** | קו מגיע לתחנה (גם דקות לפני או אחרי), הזמן לצאת לתחנה, רכב מתעכב |
| **תנאים** | קו מגיע בתוך כמה דקות, יש זמן אמת בתחנה |
| **פעולות** | קבלת זמני הגעה, רענון תחנה, חיפוש תחנות, קביעה וביטול של התראה, בניית לוח הזמנים מחדש |

לדוגמה, התראה לטלפון שתי דקות לפני שצריך לצאת לקו 402:

<div dir="ltr">

```yaml
triggers:
  - trigger: israel_transit.leave
    target:
      device_id: DEVICE_ID
    options:
      line: "402"
      offset:
        minutes: 2
actions:
  - action: notify.send_message
    target:
      entity_id: notify.my_phone
    data:
      message: "קו {{ trigger.line }} בדרך, לצאת בעוד {{ trigger.leave_minutes }} דקות"
```

</div>

כל השדות, דוגמאות נוספות ועוזר קולי: **[מדריך האוטומציות][docs-automations]**.

## עדכון הנתונים

- **זמן אמת** מגיע מ-[curlbus][curlbus]. כשהוא לא עונה, הזמן מוערך ממיקום האוטובוס לפי [open-bus][open-bus], ומסומן "משוער". כשגם זה לא זמין, מוצג לוח הזמנים.
- **לוח הזמנים** נשמר אצלך ומכסה את כל הארץ. הוא נבדק פעם ביום ונבנה מחדש רק כשמשרד התחבורה מפרסם קובץ חדש, בדרך כלל מדי לילה.
- **כשאין נסיעות קרובות** התחנה נשאלת לעיתים רחוקות יותר.

הסבר מלא ושימוש הוגן: **[איך הנתונים מתעדכנים][docs-data]**.

## מגבלות ידועות

- לרכבת הקלה בירושלים, לרכבלית ולכרמלית אין זמן אמת. מוצג לוח הזמנים.
- יותר מכ-12 תחנות עלולות להגיע למגבלת הבקשות של curlbus, ואז חלקן יציגו לפעמים את לוח הזמנים.
- לוח הזמנים תופס כ-70MB, ובזמן הבנייה צריך עוד כ-500MB פנויים. הוא לא נכנס לגיבויים.
- הפעלה מחדש של Home Assistant מוחקת התראות שעוד לא נשלחו.

[הרשימה המלאה][docs-data-limits]

## פתרון תקלות

| הבעיה | מה עושים |
| --- | --- |
| הודעה על לוח הזמנים ב**הגדרות ← תיקונים** | לוחצים עליה ואז **שליחה**. אם זה נכשל, הסיבה מוצגת בחלון. |
| "אין כרגע זמן אמת" בכרטיס | לא צריך לעשות כלום. זמן האמת חוזר לבד. |
| אין רציף או עיכוב ברכבת | בוחרים **תחנת יעד ברכבת** בהגדרות התחנה. |
| הכרטיס לא מופיע | מרעננים את הדפדפן ומנקים את המטמון שלו. |
| הכרטיס לא מופיע בלוח במצב YAML | מוסיפים את `/israel_transit/israel-transit-card.js` כמשאב מסוג JavaScript module. |

עדיין לא עובד? [פותחים תקלה][issues] ומצרפים את קובץ האבחון מ**הגדרות ← מכשירים ושירותים ← Israel Transit ← ⋮ ← הורדת אבחון**.

<details>
<summary>הפעלת לוג מפורט</summary>

מוסיפים ל-`configuration.yaml` ומפעילים מחדש:

<div dir="ltr">

```yaml
logger:
  default: warning
  logs:
    custom_components.israel_transit: debug
```

</div>
</details>

## הסרה

1. ב**הגדרות ← מכשירים ושירותים ← Israel Transit** בוחרים **⋮ ← מחיקה**. התחנות, החיישנים ולוח הזמנים נמחקים.
2. מסירים את Israel Transit מה-Marketplace או מ-HACS, ומפעילים מחדש את Home Assistant.
3. אם הכרטיס עדיין מופיע ב**הגדרות ← לוחות מחוונים ← ⋮ ← משאבים**, מוחקים אותו משם.

## פיתוח

<details>
<summary>בנייה ובדיקות</summary>

<div dir="ltr">

```bash
npm ci && npm run build
python -m pytest
python -m pytest -c pytest-ha.ini
python -m mypy
python -m ruff check custom_components tests
node --test "tests/js/*.test.mjs"
```

</div>

`npm run build` בונה את הכרטיס מ-`src/` אל `custom_components/israel_transit/www/`. כדי לראות אותו בלי Home Assistant מריצים `python -m http.server 8777` ופותחים את `http://localhost:8777/dev/preview.html`.

</details>

תיקונים והצעות מתקבלים בשמחה, ב-[Issues][issues] או ב-Pull Request.

## קרדיטים

הנתונים באדיבות משרד התחבורה, [curlbus][curlbus] של elad661, [open-bus][open-bus] של הסדנא לידע ציבורי (MIT) ורכבת ישראל. המפה: [MapLibre GL JS][maplibre] (BSD-3), אריחים של [VersaTiles][versatiles] ונתונים של © [OpenStreetMap][osm]. האייקונים מ-[Material Design Icons][mdi] (Apache 2.0).

## רישיון

[MIT][license] © Yosef Chai

</div>

[docs-card]: https://github.com/yosef-chai/israel-transit/blob/main/docs/card.md
[docs-automations]: https://github.com/yosef-chai/israel-transit/blob/main/docs/automations.md
[docs-data]: https://github.com/yosef-chai/israel-transit/blob/main/docs/data.md
[docs-data-limits]: https://github.com/yosef-chai/israel-transit/blob/main/docs/data.md#מגבלות-ידועות
[maplibre]: https://maplibre.org
[versatiles]: https://versatiles.org
[osm]: https://www.openstreetmap.org/copyright
[mdi]: https://pictogrammers.com/library/mdi/
[release]: https://github.com/yosef-chai/israel-transit/releases/latest
[release-badge]: https://img.shields.io/github/v/release/yosef-chai/israel-transit
[ha]: https://www.home-assistant.io
[ha-badge]: https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Fyosef-chai%2Fisrael-transit%2Fmain%2Fhacs.json&query=%24.homeassistant&prefix=%E2%89%A5%20&label=Home%20Assistant&logo=homeassistant&color=41BDF5
[validate]: https://github.com/yosef-chai/israel-transit/actions/workflows/validate.yml
[validate-badge]: https://img.shields.io/github/actions/workflow/status/yosef-chai/israel-transit/validate.yml?branch=main&label=validate
[tests]: https://github.com/yosef-chai/israel-transit/actions/workflows/tests.yml
[tests-badge]: https://img.shields.io/github/actions/workflow/status/yosef-chai/israel-transit/tests.yml?branch=main&label=tests
[license]: https://github.com/yosef-chai/israel-transit/blob/main/LICENSE
[license-badge]: https://img.shields.io/github/license/yosef-chai/israel-transit
[issues]: https://github.com/yosef-chai/israel-transit/issues
[curlbus]: https://curlbus.app
[open-bus]: https://github.com/hasadna/open-bus-siri-requester
[my-marketplace]: https://my.home-assistant.io/redirect/marketplace_repository/?owner=yosef-chai&repository=israel-transit&category=integration
[my-marketplace-badge]: https://my.home-assistant.io/badges/marketplace_repository.svg
[my-flow]: https://my.home-assistant.io/redirect/config_flow_start/?domain=israel_transit
[my-flow-badge]: https://my.home-assistant.io/badges/config_flow_start.svg
