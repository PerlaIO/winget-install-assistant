# winget-install-assistant (MCP Server)

שרת MCP מקומי מבוסס Python ו-`stdio` לניהול, בדיקה והתקנה של תוכנות ב-Windows באמצעות `winget`.

הזרימה: **בדיקה ← תוכנית (שואל רק מה שחשוב) ← אישור מפורש ← התקנה ברקע ← אימות**.

---

## איך זה עובד?

השרת פועל כתהליך מקומי (`stdio`) ומתחבר ללקוח או כלי בדיקה התומך ב-MCP (כגון MCP Inspector, Claude Desktop, Claude Code או Cursor):

1. הלקוח מפעיל את השרת (`venv\Scripts\python.exe main.py`) ושולח `initialize` ו-`tools/list`.
2. השרת חושף את הכלים הזמינים ואת התיאור/סכמה שלהם.
3. הלקוח מפעיל כלי (`tools/call`) ומקבל תוצאה מובנית (או הודעת שגיאה מובנית).

> **חשוב (`stdio`):** `stdout` משמש להעברת הודעות הפרוטוקול, ולכן אסור להדפיס פלט רגיל ל-`stdout` מתוך הקוד.
> לוגים נרשמים ל-`stderr` בלבד.

---

## הכלים הזמינים בשרת

| כלי | מה הוא עושה | סוג |
|---|---|---|
| `check_app_status` | בודק אם אפליקציה מותקנת, האם `winget` זמין ואילו חבילות מתאימות קיימות | קריאה בלבד |
| `build_install_plan` | בונה תוכנית התקנה (`plan_id`, פקודה, אזהרות ושאלות החלטה) **מבלי להתקין** | קריאה בלבד |
| `start_install` | מפעיל התקנה ברקע ומחזיר `job_id`. דורש `confirm=true` | דורש אישור |
| `get_install_status` | בודק מצב התקנה (`running` / `completed` / `failed` / `cancelled` / `timed_out`), התקדמות ושורות לוג אחרונות | קריאה בלבד |
| `verify_installation` | מאמת שההתקנה הושלמה כראוי | קריאה בלבד |
| `cancel_install` | מבטל התקנה פעילה. דורש `confirm=true` (עלול להשאיר התקנה חלקית) | דורש אישור |

כל תוצאה היא `{"ok": true, ...}` או `{"ok": false, "error": {"code", "message", "hint"}}`.

---

## מבנה הפרויקט

```
main.py                    נקודת כניסה (python main.py)
install_assistant/
  server.py                FastMCP + 6 הכלים (התיאורים הם מה שהמודל קורא)
  models.py                מודלי Pydantic לקלט ולפלט, עם חיתוך גדלים
  planner.py               שאלות החלטה + תוכנית התקנה קפואה
  winget.py                עטיפה בטוחה ל-winget ול-vswhere, פרסור טבלאות
  jobs.py                  תוכניות + ניהול התקנות ברקע (asyncio)
  catalog.py               אפליקציות מוכרות (Paint, 7-Zip, Notepad++), מזהי Visual Studio
  results.py               תוצאות מובנות ושגיאות
tests/                     בדיקות יחידה, winget מדומה, בדיקת קצה-לקצה
```

---

## דרישות מקדימות

- Windows 10/11 עם `winget` (מותקן בדרך כלל עם "App Installer"). בדיקה: `winget --version`
- Python 3.10 ומעלה. בדיקה: `python --version`
- Node.js (רק להרצת MCP Inspector דרך `npx`)

> מומלץ למקם את הפרויקט בנתיב באנגלית בלבד, למשל `C:\Projects\winget-install-mcp`.
> נתיבים עם עברית עלולים לגרום לבעיות בקובצי הגדרות של לקוחות MCP.

---

## התקנה והרצה מקומית

מתוך תיקיית הפרויקט:

```powershell
python -m venv venv
venv\Scripts\pip install -r requirements.txt
```

בדיקת הרצה (השרת פשוט ממתין להודעות MCP מ-`stdin`; יציאה עם `Ctrl+C`):

```powershell
venv\Scripts\python.exe main.py
```

אם משתמשים ב-`uv`: `uv sync` ואז `uv run main.py`.

---

## בדיקה ויזואלית בדפדפן באמצעות MCP Inspector

להפעלת ממשק בדיקה אינטראקטיבי מול השרת:

```powershell
npx @modelcontextprotocol/inspector venv\Scripts\python.exe main.py
```

1. בממשק שנפתח בדפדפן לוחצים `Connect`.
2. עוברים ללשונית **Tools** ← `List Tools`, בוחרים כלי, מזינים פרמטרים ומריצים.
3. בוחנים את התוצאה ואת הודעות הפרוטוקול בחלונית **Messages**.

סדר בדיקה מומלץ:

| # | כלי | פרמטרים |
|---|---|---|
| 1 | `check_app_status` | `app`: `7zip` |
| 2 | `build_install_plan` | `app`: `7zip` (מחזיר `plan_id`) |
| 3 | `start_install` | `plan_id`: הערך שחזר, `confirm`: `false` ← אמור לחזור `needs_confirmation` ולא להתקין כלום |

אם הכול עובד, השרת תקין.

חלופה (כשמותקן `mcp[cli]`): `venv\Scripts\mcp dev main.py`

---

## חיבור ללקוח AI

### Claude Desktop

פותחים את `%APPDATA%\Claude\claude_desktop_config.json` (או: Settings ← Developer ← Edit Config) ומוסיפים את הבלוק הבא עם **נתיבים מלאים** (שימו לב ל-`\\` כפול):

```json
{
  "mcpServers": {
    "winget-install-assistant": {
      "command": "C:\\Projects\\winget-install-mcp\\venv\\Scripts\\python.exe",
      "args": ["C:\\Projects\\winget-install-mcp\\main.py"]
    }
  }
}
```

לאחר מכן **סוגרים את Claude Desktop לגמרי** (כולל מה-tray) ופותחים מחדש. הכלים יופיעו באייקון הכלים בצ'אט.

אם כבר קיימים שרתים אחרים בקובץ, מוסיפים את `winget-install-assistant` בתוך `mcpServers` הקיים ולא יוצרים בלוק שני.

עם `uv` במקום venv:

```json
{
  "mcpServers": {
    "winget-install-assistant": {
      "command": "uv",
      "args": ["--directory", "C:\\Projects\\winget-install-mcp", "run", "main.py"]
    }
  }
}
```

### Claude Code

```powershell
claude mcp add winget-install-assistant -- C:\Projects\winget-install-mcp\venv\Scripts\python.exe C:\Projects\winget-install-mcp\main.py
```

### Cursor

בקובץ `.cursor/mcp.json` מדביקים את אותו בלוק `mcpServers` כמו ב-Claude Desktop.

---

## הדגמה לכיתה

1. **מהירה:** "תבדוק אם Paint מותקן". (בדרך כלל כבר מותקן עם Windows, וזה מציג את מסלול "אין צורך בפעולה".) אחר כך: "תתקין 7-Zip" ← תוכנית ← אישור ← מעקב ← אימות.
2. **כבדה:** "תתקין Visual Studio". הסוכן ישאל על מהדורה ו-workloads, יציג תוכנית עם אזהרות UAC וגודל, ימתין לאישור שלך, ואז יעקוב אחרי ההתקנה.

---

## התקנות ארוכות בלי timeout

קריאת MCP חייבת להחזיר תשובה מהר, אבל התקנה של Visual Studio יכולה לקחת עשרות דקות:

- `start_install` רק **משגר** את התהליך (`asyncio.create_subprocess_exec`), שומר אותו כ-job ומחזיר `job_id` תוך אלפיות שנייה.
- משימת רקע קוראת את פלט ההתקנה ושומרת את קוד היציאה.
- הסוכן שואל סטטוס עם `get_install_status` (מהיר) כל כמה שניות.
- מגבלת זמן לכל job (ברירת מחדל 60 דקות, מקסימום 180) סוגרת התקנה תקועה.
- אם ההתקנה שותקת 45 שניות, הסטטוס מציג `attention`: בדרך כלל חלון UAC או חלון התקנה שממתין למשתמש על המסך.

---

## הערות אבטחה ותפעול

- פעולות התקנה וביטול דורשות אישור מפורש (`confirm=true`).
- תוכנית פגה אחרי 30 דקות, כל תוכנית מפעילה התקנה אחת בלבד, ואפשר להריץ התקנה אחת בכל רגע.
- אין שימוש ב-`shell`: הפקודות מורכבות כרשימת ארגומנטים, ומזהי חבילות, גרסאות ו-workloads עוברים ולידציה.
- המודל לא מספק נתיבים לשרת בכלל.
- חלון UAC יופיע על המסך של המשתמש. השרת לא יכול ללחוץ עליו, והתוכנית מזהירה על כך מראש.
- פלטים והודעות שגיאה מוחזרים במבנה עקבי וחתוכים לגודל סביר כדי לא להציף את ההקשר של המודל.

---

## כיסוי דרישות הצ'קליסט

| דרישה | איפה ממומשת |
|---|---|
| לפחות 3 כלים בשמות `verb_noun`, ותיאורים עם מה / `Use when` / פרמטרים / החזרה | `install_assistant/server.py` |
| טיפוסים קפדניים ו-Pydantic על קלט **ופלט** | `models.py` (`strict=True`), `mypy --strict` נקי |
| שגיאות מובנות (`ok`, `error.code`, `hint`), בלי חריגות גולמיות | `results.py` (`guarded`, `parse_input`) |
| הגבלת פלט | `models.py` (חיתוך מחרוזות ורשימות), `results.emit` (תקרה של 12,000 תווים), `winget.py` (תקרה של 200,000 תווים לפלט גולמי), `jobs.py` (טבעת של 400 שורות לוג, עד 50 מוחזרות) |
| בלי `print()`, לוגים ל-`stderr`, פלט תהליכי בן עובר ב-pipe ולא יורש | `server.py` (logging), `winget.py`, `jobs.py` |
| בלי `shell=True`, רק רשימות ארגומנטים, ולידציה של מזהים/גרסאות/workloads, שאילתה לא יכולה להתחיל ב-`-` | `winget.py`, `models.py` |
| נתיבים | המודל לא מספק נתיבים. `WINGET_PATH` (הוק לבדיקות) חייב להיות נתיב מוחלט לקובץ קיים, ו-`vswhere` נקרא ממיקום ההתקנה הקבוע שלו |
| אישור מפורש לפעולות מסוכנות/ארוכות | `start_install` ו-`cancel_install` דורשים `confirm=true`; תוכנית פגה אחרי 30 דקות; תוכנית אחת = job אחד; התקנה אחת בכל רגע |

---

## בדיקות אוטומטיות (לא חובה)

```powershell
venv\Scripts\pip install -r requirements-dev.txt
venv\Scripts\python -m pytest
venv\Scripts\python tests\e2e_client.py
venv\Scripts\mypy
```

בדיקת הקצה-לקצה משתמשת ב-`winget` מדומה (`tests/fake_winget.py`), ולכן אינה מתקינה דבר במחשב.

---

## פתרון בעיות

| בעיה | פתרון |
|---|---|
| `WINGET_NOT_FOUND` | ודאו ש-`winget --version` עובד בטרמינל רגיל, והפעילו מחדש את הלקוח |
| הכלים לא מופיעים ב-Claude Desktop | בדקו שהנתיבים מלאים עם `\\` כפול, שאין שגיאת JSON, וסגרו את האפליקציה לגמרי לפני פתיחה מחדש |
| `JOB_ALREADY_RUNNING` | התקנה אחרת עדיין רצה: בדקו אותה עם `get_install_status` או בטלו אותה |
| `PLAN_EXPIRED` / `PLAN_ALREADY_USED` | בנו תוכנית חדשה עם `build_install_plan` ואשרו שוב |
| ההתקנה "תקועה" | בדקו אם מחכה חלון UAC או חלון התקנה בשורת המשימות |
| שגיאות בשרת | הלוגים נמצאים ב-`stderr` (בחלונית של Inspector או בתיקיית הלוגים של Claude) |
