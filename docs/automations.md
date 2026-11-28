<div dir="rtl">

[חזרה ל-README](../README.md)

# אוטומציות

בטריגרים ובתנאים בוחרים תחנה כיעד (target): את המכשיר שלה או אחת מהישויות שלה.

## טריגר "קו מגיע לתחנה"

מופעל כשרכב מגיע לתחנה, או זמן קבוע לפני או אחרי.

| שדה | הסבר |
| --- | --- |
| `line` | מספר הקו. ריק לכל הקווים. |
| `offset` | כמה זמן לפני או אחרי ההגעה. ריק לרגע ההגעה. |
| `offset_type` | `before` או `after`. |

<div dir="ltr">

```yaml
triggers:
  - trigger: israel_transit.arrival
    target:
      device_id: DEVICE_ID
    options:
      line: "18"
      offset:
        minutes: 6
      offset_type: before
actions:
  - action: notify.send_message
    target:
      entity_id: notify.my_phone
    data:
      message: >
        קו {{ trigger.line }} ל{{ trigger.destination }} מגיע
        ב-{{ as_local(trigger.eta).strftime('%H:%M') }}
```

</div>

טוב לדעת:

- הטריגר מופעל פעם אחת לכל נסיעה. כשהזמן החי משתנה, רגע ההפעלה זז איתו.
- אם הרגע הוקדם ועבר, הטריגר עדיין מופעל עד שתי דקות אחריו. מאוחר יותר הוא לא מופעל, וב-trace של האוטומציה מופיע שהרגע הוחמץ.
- עם `after` הטריגר מופעל גם אחרי שהרכב ירד מהרשימה. נסיעה שבוטלה לפני שהגיעה לא מפעילה אותו.
- רגע שעבר בזמן ש-Home Assistant היה כבוי, או לפני שהאוטומציה נטענה, לא יופעל.

## טריגר "הזמן לצאת לתחנה"

מופעל כשצריך לצאת מהבית כדי להספיק רכב: שעת ההגעה פחות זמן ההליכה של התחנה, ועוד `offset` לפני כן אם נבחר. עוקב אחרי הזמן החי, ומופעל פעם אחת לכל נסיעה, כמו "קו מגיע לתחנה". בתחנה בלי זמן הליכה הוא מופעל ברגע ההגעה.

| שדה | הסבר |
| --- | --- |
| `line` | מספר הקו. ריק לכל הקווים. |
| `offset` | כמה זמן לפני רגע היציאה להזכיר. ריק לרגע היציאה עצמו. |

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
  - action: light.turn_on
    target:
      entity_id: light.entrance
    data:
      flash: short
  - action: tts.speak
    target:
      entity_id: tts.home_assistant_cloud
    data:
      media_player_entity_id: media_player.hallway
      message: >
        קו {{ trigger.line }} בדרך, כדאי לצאת בעוד {{ trigger.leave_minutes }} דקות
```

</div>

## טריגר "רכב מתעכב"

מופעל פעם אחת לכל נסיעה, כשהעיכוב מגיע ל-`min_delay` דקות. עובד לכל נסיעה חיה שזוהתה בלוח הזמנים: אוטובוס, מונית שירות או רכבת.

<div dir="ltr">

```yaml
triggers:
  - trigger: israel_transit.delay
    target:
      device_id: DEVICE_ID
    options:
      min_delay: 10
```

</div>

בכל הטריגרים זמינים המשתנים `trigger.stop_code`, ‏`trigger.line`, ‏`trigger.line_ref`, ‏`trigger.destination`, ‏`trigger.operator`, ‏`trigger.eta`, ‏`trigger.minutes`, ‏`trigger.is_realtime`, ‏`trigger.estimated`, ‏`trigger.vehicle_ref`, ‏`trigger.platform`, ‏`trigger.delay_minutes`, ‏`trigger.scheduled`, ‏`trigger.train_number`, ‏`trigger.walk_minutes`, ‏`trigger.leave_at` ו-`trigger.leave_minutes`. ‏`trigger.minutes` הוא מספר הדקות מרגע ההפעלה עד ההגעה, ו-`trigger.leave_minutes` עד שצריך לצאת מהבית, כך שטריגר שהופעל באיחור מראה כמה זמן באמת נשאר.

## תנאים

| תנאי | מתקיים כש |
| --- | --- |
| `israel_transit.is_arriving_within` | רכב (של `line`, או של כל קו) מגיע בתוך `minutes` דקות. |
| `israel_transit.is_realtime_available` | לתחנה יש עכשיו זמן אמת, כולל זמן משוער מ-open-bus. |

אם בוחרים כמה תחנות, מספיק שאחת מהן מקיימת את התנאי. תחנה שעדיין אין לה נתונים לא מקיימת אותו.

<div dir="ltr">

```yaml
conditions:
  - condition: israel_transit.is_arriving_within
    target:
      device_id: DEVICE_ID
    options:
      line: "36"
      minutes: 10
```

</div>

## פעולות

| פעולה | הסבר |
| --- | --- |
| `israel_transit.get_arrivals` | מחזירה את זמני ההגעה לכל קוד תחנה, גם לתחנה שלא הוגדרה. |
| `israel_transit.refresh_stop` | מעדכנת תחנה מוגדרת עכשיו, בלי לחכות לסבב הבא. |
| `israel_transit.search_stops` | מחפשת תחנות ומחזירה `stops`. |
| `israel_transit.rebuild_timetable` | מורידה ובונה מחדש את לוח הזמנים המקומי. |
| `israel_transit.notify_arrival` | התראה אחת לטלפון כשהרכב הבא של `line` נמצא `minutes` דקות או `stops` תחנות מהתחנה. |
| `israel_transit.cancel_arrival_alert` | מבטלת התראה שנקבעה לאותה תחנה, קו ונמענים. |

כל הגעה ש-`get_arrivals` מחזירה כוללת `line_name`, ‏`line_ref`, ‏`eta`, ‏`minutes`, ‏`is_realtime`, ‏`estimated`, ‏`destination`, ‏`operator`, ‏`route_type`, ‏`platform`, ‏`delay_minutes`, ‏`scheduled`, ‏`cancelled`, ‏`train_number` ו-`leave_minutes` (דקות עד שצריך לצאת, שלילי כשכבר מאוחר מדי), ובזמן אמת גם `vehicle_lat`, ‏`vehicle_lon` ו-`departed`. נסיעות שבוטלו מופיעות עם `cancelled: true`, ואפשר לסנן אותן בתבנית. בתשובה יש גם `summary`, משפט מוכן להקראה על כל הלוח, `walk_minutes`, ו-`next_service` כשאין נסיעות בשעות הקרובות.

`notify_arrival` יורה פעם אחת, לרכב הראשון של הקו שמגיע לסף אחרי שההתראה נקבעה. רכב שכבר קרוב יותר ברגע הקביעה לא נספר. `stops` צריך מיקום חי של הרכב. בלעדיו קובעות הדקות, שברירת המחדל שלהן 5, או 1 כשנבחר `stops`. בלי `notify_entity_id` ההתראה נשלחת לטלפונים של המשתמש שקבע אותה, דרך `notify.send_message`. היא תקפה עד שעתיים, ולא שורדת הפעלה מחדש. בכל התראה נשלח גם האירוע `israel_transit_arrival_alert` עם `stop_code`, ‏`line`, ‏`eta`, ‏`stops_away`, ‏`title` ו-`message`, כך שאפשר להפעיל ממנו גם רמקול או נורה.

<div dir="ltr">

```yaml
action: israel_transit.notify_arrival
data:
  stop_code: 21023
  line: "36"
  minutes: 5
  notify_entity_id: notify.pixel_8
```

</div>

<details>
<summary>"מתי מגיע ה-36?" ברמקול</summary>

<div dir="ltr">

```yaml
actions:
  - action: israel_transit.get_arrivals
    data:
      stop_code: 21023
      lines: ["36"]
    response_variable: board
  - action: tts.speak
    target:
      entity_id: tts.home_assistant_cloud
    data:
      media_player_entity_id: media_player.kitchen
      message: "{{ board.summary }}"
```

</div>

`summary` כבר כולל את הקו, היעד, הדקות, העיכוב, ומתי השירות חוזר בלילה ובשבת. לניסוח משלכם, השדות של כל הגעה נמצאים ב-`board.arrivals`.

</details>

<details>
<summary>התראה חמש דקות לפני, רק בימי עבודה</summary>

<div dir="ltr">

```yaml
triggers:
  - trigger: israel_transit.arrival
    target:
      device_id: DEVICE_ID
    options:
      line: "18"
      offset:
        minutes: 5
      offset_type: before
conditions:
  - condition: state
    entity_id: binary_sensor.workday_sensor
    state: "on"
actions:
  - action: notify.send_message
    target:
      entity_id: notify.my_phone
    data:
      message: "קו 18 מגיע בעוד {{ trigger.minutes }} דקות"
```

</div>
</details>

## Assist ועוזר קולי

לעוזר עם מודל שפה (OpenAI, Google, Anthropic, Ollama וכו') שמוגדר עם **Assist** ב"שליטה ב-Home Assistant", האינטגרציה מוסיפה כלי משלה, `israel_transit__get_arrivals`, מ-Home Assistant 2026.8. אין צורך בסקריפט או בחשיפת ישויות: שואלים "מתי הקו הבא לתל אביב?", "הרכבת שלי מאחרת?" או "מתי צריך לצאת?", והמודל מקבל את הלוח של התחנות המוגדרות עם משפט סיכום, עיכובים, ביטולים ומתי השירות חוזר בלילה ובשבת.

בלי מודל שפה, אפשר לחשוף ל-Assist סקריפט שמפעיל את `get_arrivals` ומחזיר את `summary`, כמו בדוגמת הרמקול למעלה.

## חיישנים ומאפיינים

| ישות | הסבר |
| --- | --- |
| `sensor.<stop>_next_arrival` | שעת ההגעה הקרובה (timestamp). |
| `sensor.<stop>_line_<line>_next_arrival` | שעת ההגעה הקרובה של קו במעקב. |
| `sensor.<stop>_upcoming_arrivals` | מספר ההגעות (אבחון), בלי נסיעות שבוטלו. המאפיין `arrivals` מכיל את כל הרשימה, והוא לא נשמר בהיסטוריה. |
| `sensor.<stop>_leave_by` | מתי לצאת מהבית (timestamp) כדי להספיק את הנסיעה הבאה שעוד אפשר להגיע אליה. רק כשהוגדר זמן הליכה. |
| `sensor.<stop>_line_<line>_leave_by` | אותו דבר, לקו במעקב. |

לחיישני ההגעה יש המאפיינים `is_realtime` (זמן חי או מלוח הזמנים), `estimated` (זמן חי שהוערך ממיקום האוטובוס כי curlbus לא ענה), `scheduled` (השעה המתוכננת, כשהנסיעה זוהתה), `delay_minutes` (‏0 הוא בזמן, ריק הוא לא ידוע), `platform` ו-`train_number`. לחיישן `arrivals` יש גם `updated_at`, מתי התקבל העדכון האחרון, ו-`realtime_source`: ‏`curlbus`, ‏`open_bus` או ריק כשאין זמן אמת. כשאין שום נסיעה בשעות הקרובות, לחיישן ההגעה של התחנה ולחיישן `arrivals` יש `next_service`: מתי השירות חוזר לפי לוח הזמנים.

חיישן "לצאת עד" הוא חותמת זמן, ולכן עובד עם טריגר הזמן הרגיל של Home Assistant, כולל היסט:

<div dir="ltr">

```yaml
triggers:
  - trigger: time
    at:
      entity_id: sensor.home_stop_leave_by
      offset: "-00:02:00"
```

</div>

</div>
