<?php
/**
 * گالری محصولات v3 — سازگار با PHP 7.4+
 * ویژگی‌ها: صفحه‌بندی سریع، جستجو، فیلتر دسته‌بندی، نمایش بهینه عکس/ویدئو/گیف،
 * مدیریت خطای تصاویر، لایت‌باکس، و جلوگیری از بارگذاری هم‌زمان ده‌ها ویدئو.
 * آدرس: https://stlkala.com/gallery.php
 */
header('Content-Type: text/html; charset=utf-8');
header('X-Robots-Tag: noindex, nofollow, noarchive, nosnippet');
header('Cache-Control: private, no-store, no-cache, must-revalidate, max-age=0');
header('Pragma: no-cache');

if (session_status() === PHP_SESSION_NONE) {
    session_start();
}

// پیشنهاد امنیتی: می‌توانید اطلاعات دیتابیس یا رمز اختصاصی را در فایل gallery-config.php کنار همین فایل قرار دهید
$DB_HOST = 'localhost';
$DB_NAME = 'elecset3_tgarchive';
$DB_USER = 'elecset3_tguser';
$DB_PASS = 'Tglo0qHPOrMVX-6OgzQvI!7x';
$GALLERY_PASSWORD = '';
if (is_file(__DIR__ . '/gallery-config.php')) {
    require __DIR__ . '/gallery-config.php';
}

try {
    $pdo = new PDO(
        "mysql:host=$DB_HOST;dbname=$DB_NAME;charset=utf8mb4",
        $DB_USER,
        $DB_PASS,
        [
            PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
            PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
        ]
    );
} catch (PDOException $e) {
    http_response_code(500);
    exit('<h1 style="font-family:sans-serif;direction:rtl;text-align:center;margin-top:60px">خطای اتصال دیتابیس</h1>');
}

if (isset($_GET['logout'])) {
    unset($_SESSION['stlkala_gallery_admin']);
    header('Location: gallery.php');
    exit;
}

$loginError = '';
if ($_SERVER['REQUEST_METHOD'] === 'POST' && isset($_POST['gallery_password'])) {
    $entered = (string)$_POST['gallery_password'];
    $authed = false;
    if ($GALLERY_PASSWORD !== '' && hash_equals($GALLERY_PASSWORD, $entered)) {
        $authed = true;
    } else {
        try {
            $admRows = $pdo->query("SELECT password_hash FROM users WHERE role = 'admin' AND status = 'active'")->fetchAll();
            foreach ($admRows as $ar) {
                if (!empty($ar['password_hash']) && password_verify($entered, (string)$ar['password_hash'])) {
                    $authed = true;
                    break;
                }
            }
        } catch (Throwable $e) {}
    }
    if ($authed) {
        $_SESSION['stlkala_gallery_admin'] = true;
        header('Location: gallery.php');
        exit;
    }
    $loginError = 'رمز عبور مدیریت نادرست است.';
}

if (empty($_SESSION['stlkala_gallery_admin'])) {
    http_response_code(401);
    ?><!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow, noarchive, nosnippet">
<title>ورود اختصاصی مدیر</title>
<style>
  * { box-sizing:border-box; margin:0; padding:0; }
  body { min-height:100vh; display:flex; align-items:center; justify-content:center; padding:20px;
    background:#0f1420; color:#e8edf5; font-family:Vazirmatn,Tahoma,sans-serif; }
  .box { width:100%; max-width:380px; background:#171f2e; border:1px solid #26324c; border-radius:18px; padding:28px; }
  h1 { font-size:18px; margin-bottom:8px; text-align:center; }
  p { font-size:12px; color:#8fa0b8; text-align:center; margin-bottom:18px; }
  input { width:100%; padding:11px 14px; border-radius:12px; border:1px solid #2c3a57;
    background:#0f1420; color:#fff; font-size:14px; margin-bottom:12px; text-align:center; }
  button { width:100%; padding:11px; border:0; border-radius:12px; background:#4f8cff;
    color:#fff; font-weight:700; font-size:14px; cursor:pointer; }
  .err { background:rgba(239,68,68,.15); border:1px solid rgba(239,68,68,.4); color:#fca5a5;
    font-size:12px; padding:8px 12px; border-radius:10px; margin-bottom:12px; text-align:center; }
</style>
</head>
<body>
  <form class="box" method="post">
    <h1>دسترسی خصوصی گالری</h1>
    <p>این صفحه عمومی نیست و فقط با رمز مدیریت Stlkala قابل مشاهده است.</p>
    <?php if ($loginError !== ''): ?><div class="err"><?= htmlspecialchars($loginError, ENT_QUOTES, 'UTF-8') ?></div><?php endif; ?>
    <input type="password" name="gallery_password" placeholder="رمز عبور مدیر" required autofocus>
    <button type="submit">ورود به گالری</button>
  </form>
</body>
</html><?php
    exit;
}

$cols = [];
try {
    $cols = $pdo->query('SHOW COLUMNS FROM tg_messages')->fetchAll(PDO::FETCH_COLUMN);
} catch (Throwable $e) {}
$hasUpdated = in_array('updated_at', $cols, true);
$hasCreated = in_array('created_at', $cols, true);
$extraCols = ($hasUpdated ? ', updated_at' : '') . ($hasCreated ? ', created_at' : '');

$rows = $pdo->query(
    "SELECT id, channel, date, title, description, text, category, tags,
            has_media, media_name, media_path, media_url, media_mime,
            product_folder, link{$extraCols}
     FROM tg_messages
     ORDER BY " . ($hasUpdated ? 'updated_at DESC, ' : ($hasCreated ? 'created_at DESC, ' : '')) . "CAST(id AS SIGNED) DESC"
)->fetchAll();

function h($s) {
    return htmlspecialchars((string)$s, ENT_QUOTES, 'UTF-8');
}

function encode_media_url($url) {
    $url = trim((string)$url);
    if ($url === '') {
        return '';
    }
    $parts = parse_url($url);
    if (!$parts || empty($parts['scheme']) || empty($parts['host'])) {
        return $url;
    }
    $path = isset($parts['path']) ? $parts['path'] : '';
    $segments = explode('/', $path);
    $encoded = [];
    foreach ($segments as $seg) {
        $encoded[] = rawurlencode(rawurldecode($seg));
    }
    $out = $parts['scheme'] . '://' . $parts['host'];
    if (!empty($parts['port'])) {
        $out .= ':' . $parts['port'];
    }
    $out .= implode('/', $encoded);
    if (!empty($parts['query'])) {
        $out .= '?' . $parts['query'];
    }
    return $out;
}

function is_archive_file(array $m) {
    $n = strtolower((string)$m['media_name']);
    $u = strtolower((string)$m['media_url']);
    $mime = strtolower((string)$m['media_mime']);
    if ($n !== '' && preg_match('/\.(zip|rar|7z|stl|3mf|obj|step|stp|gcode|amf|ply)$/i', $n)) {
        return true;
    }
    if ($u !== '' && preg_match('/\.(zip|rar|7z|stl|3mf|obj|step|stp|gcode|amf|ply)(\?|$)/i', $u)) {
        return true;
    }
    return in_array($mime, ['application/zip', 'application/x-rar-compressed', 'application/x-7z-compressed'], true);
}

function is_gif(array $m) {
    $n = strtolower((string)$m['media_name']);
    return substr($n, -4) === '.gif' || (string)$m['media_mime'] === 'image/gif';
}

function is_video(array $m) {
    return $m['has_media'] === 'video' || substr((string)$m['media_mime'], 0, 6) === 'video/';
}

function is_visual(array $m) {
    if (empty($m['media_url']) || is_archive_file($m)) {
        return false;
    }
    $mime = strtolower((string)$m['media_mime']);
    return in_array($m['has_media'], ['photo', 'video'], true)
        || is_gif($m)
        || substr($mime, 0, 6) === 'image/';
}

function clean_slug_title($slug) {
    $s = trim((string)$slug);
    $s = preg_replace('/(?:[-_.]*stlkala[-.]?com)+$/i', '', $s);
    $s = preg_replace('/(?:[-_.]*(?:zip|rar|7z|stl|3mf))+$/i', '', $s);
    $s = str_replace(['-', '_'], ' ', $s);
    $s = preg_replace('/\s+/', ' ', $s);
    return trim($s) !== '' ? trim($s) : (string)$slug;
}

function product_max_id(array $members) {
    $max = 0;
    foreach ($members as $m) {
        $id = (int)$m['id'];
        if ($id > $max) {
            $max = $id;
        }
    }
    return $max;
}

function product_title(array $members) {
    $bad = [
        'تصویر تلگرام', 'فایل تلگرام', 'ویدئو تلگرام', 'تصویر بدون توضیح',
        'سند نامشخص', 'بدون عنوان', 'پیام تلگرام',
    ];
    foreach ($members as $m) {
        $t = trim((string)$m['title']);
        if ($t !== '' && !in_array($t, $bad, true)
            && !preg_match('/^https?:/i', $t)
            && !preg_match('/^(?:media-\d+|animation-\d+|\d+)\.(jpe?g|png|mp4|gif|webp)$/i', $t)
            && !preg_match('/\.(jpe?g|png|zip|mp4|stl|3mf|rar|7z)$/i', $t)) {
            return $t;
        }
    }
    foreach ($members as $m) {
        $txt = isset($m['text']) ? trim((string)$m['text']) : '';
        if (mb_strlen($txt) > 10) {
            $firstLine = trim(strtok($txt, "\r\n"));
            if ($firstLine !== '') {
                return mb_substr($firstLine, 0, 75);
            }
        }
    }
    return clean_slug_title($members[0]['product_folder']);
}

function product_file(array $members) {
    foreach ($members as $m) {
        if (is_archive_file($m) && !empty($m['media_url'])) {
            return $m;
        }
    }
    return null;
}

function product_description(array $members) {
    foreach ($members as $m) {
        $d = trim((string)$m['description']);
        if ($d !== '' && mb_strlen($d) > 15) {
            return mb_substr($d, 0, 220);
        }
    }
    return '';
}

function product_category(array $members) {
    foreach ($members as $m) {
        $c = trim((string)$m['category']);
        if ($c !== '' && $c !== 'سایر') {
            return $c;
        }
    }
    return 'مدل سه‌بعدی';
}

function product_tags(array $members) {
    $tags = [];
    foreach ($members as $m) {
        $decoded = json_decode((string)$m['tags'], true);
        if (is_array($decoded)) {
            foreach ($decoded as $tg) {
                $tg = trim((string)$tg);
                if ($tg !== '') {
                    $tags[$tg] = true;
                }
            }
        }
    }
    return array_slice(array_keys($tags), 0, 5);
}

// گروه‌بندی ردیف‌ها (کلید ترکیبی کانال/پوشه برای پشتیبانی کامل از چند کانال)
$products = [];
$ungrouped = [];
foreach ($rows as $m) {
    if (!empty($m['media_url'])) {
        $m['media_url'] = encode_media_url($m['media_url']);
    }
    if (!empty($m['product_folder']) && !empty($m['media_url'])) {
        $key = (string)$m['channel'] . '/' . (string)$m['product_folder'];
        $products[$key][] = $m;
    } elseif (!empty($m['media_url'])) {
        $ungrouped[] = $m;
    }
}

function product_max_activity_ts(array $members) {
    $max = '';
    foreach ($members as $m) {
        $ts = !empty($m['updated_at']) ? (string)$m['updated_at'] : (!empty($m['created_at']) ? (string)$m['created_at'] : '');
        if ($ts !== '' && strcmp($ts, $max) > 0) {
            $max = $ts;
        }
    }
    return $max;
}

// مرتب‌سازی محصولات بر اساس جدیدترین زمان ثبت/استخراج، سپس تاریخ پست و شناسه عددی
uasort($products, function ($a, $b) {
    $ta = product_max_activity_ts($a);
    $tb = product_max_activity_ts($b);
    if ($ta !== $tb) {
        return strcmp($tb, $ta);
    }
    $da = isset($a[0]['date']) ? (string)$a[0]['date'] : '';
    $db = isset($b[0]['date']) ? (string)$b[0]['date'] : '';
    if ($da !== $db) {
        return strcmp($db, $da);
    }
    return product_max_id($b) <=> product_max_id($a);
});

// ساخت لیست ساختاریافته محصولات + جمع‌آوری دسته‌بندی‌ها و کانال‌ها
$categories = [];
$channels = [];
$allCards = [];
foreach ($products as $key => $members) {
    $folder = (string)$members[0]['product_folder'];
    $chan = (string)$members[0]['channel'];
    $title = product_title($members);
    $desc = product_description($members);
    $cat = product_category($members);
    $tags = product_tags($members);
    $file = product_file($members);
    $visuals = array_values(array_filter($members, 'is_visual'));
    $newest = product_max_id($members);

    if (!isset($categories[$cat])) {
        $categories[$cat] = 0;
    }
    $categories[$cat]++;
    if (!isset($channels[$chan])) {
        $channels[$chan] = 0;
    }
    $channels[$chan]++;

    $allCards[] = [
        'folder' => $folder,
        'hash' => md5($key),
        'title' => $title,
        'desc' => $desc,
        'cat' => $cat,
        'tags' => $tags,
        'file' => $file,
        'visuals' => $visuals,
        'newest' => $newest,
        'channel' => $chan,
        'search_haystack' => mb_strtolower(
            $chan . ' ' . $title . ' ' . $desc . ' ' . $cat . ' ' . implode(' ', $tags) . ' ' . $folder . ' ' . ($file ? (string)$file['media_name'] : ''),
            'UTF-8'
        ),
    ];
}
arsort($categories);
arsort($channels);

// فیلتر جستجو، دسته‌بندی و کانال
$q = isset($_GET['q']) ? trim((string)$_GET['q']) : '';
$activeCat = isset($_GET['cat']) ? trim((string)$_GET['cat']) : '';
$activeCh = isset($_GET['ch']) ? trim((string)$_GET['ch']) : '';
$onlyWithFile = isset($_GET['files']) && $_GET['files'] === '1';

$filtered = [];
$qLower = mb_strtolower($q, 'UTF-8');
foreach ($allCards as $card) {
    if ($activeCh !== '' && $card['channel'] !== $activeCh) {
        continue;
    }
    if ($activeCat !== '' && $card['cat'] !== $activeCat) {
        continue;
    }
    if ($onlyWithFile && $card['file'] === null) {
        continue;
    }
    if ($qLower !== '' && mb_strpos($card['search_haystack'], $qLower, 0, 'UTF-8') === false) {
        continue;
    }
    $filtered[] = $card;
}

// صفحه‌بندی (۲۴ محصول در هر صفحه برای بارگذاری بسیار سریع)
$perPage = 24;
$totalFiltered = count($filtered);
$totalPages = max(1, (int)ceil($totalFiltered / $perPage));
$page = isset($_GET['page']) ? max(1, (int)$_GET['page']) : 1;
if ($page > $totalPages) {
    $page = $totalPages;
}
$pageCards = array_slice($filtered, ($page - 1) * $perPage, $perPage);

function page_url($p, $q, $cat, $files, $ch = '') {
    $params = [];
    if ($q !== '') $params['q'] = $q;
    if ($cat !== '') $params['cat'] = $cat;
    if ($ch !== '') $params['ch'] = $ch;
    if ($files) $params['files'] = '1';
    if ($p > 1) $params['page'] = $p;
    return '?' . http_build_query($params);
}
?>
<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow, noarchive, nosnippet">
<title>گالری خصوصی مدیریت — مدل‌های سه‌بعدی</title>
<style>
  :root { --bg:#0f1420; --card:#171f2e; --card2:#1c2537; --txt:#e8edf5;
    --muted:#8fa0b8; --accent:#4f8cff; --accent2:#7b5cff; --radius:16px; }
  * { box-sizing:border-box; margin:0; padding:0; }
  body { background:var(--bg); color:var(--txt); font-family:Vazirmatn,Tahoma,sans-serif;
    line-height:1.7; padding-bottom:60px; }
  .hero { padding:40px 20px 26px; text-align:center;
    background:linear-gradient(135deg,#16203a 0%,#101625 60%,#131a2b 100%);
    border-bottom:1px solid #232f47; }
  .hero h1 { font-size:28px; background:linear-gradient(90deg,var(--accent),var(--accent2));
    -webkit-background-clip:text; background-clip:text; color:transparent; }
  .hero p { color:var(--muted); margin-top:8px; font-size:14px; }
  .logout-btn { display:inline-block; margin-top:12px; padding:6px 14px; border-radius:10px;
    background:#1c2537; border:1px solid #2b3957; color:#cbd5e1; font-size:12px; text-decoration:none; }
  .stats { display:flex; gap:12px; justify-content:center; margin-top:16px; flex-wrap:wrap; }
  .stat { background:var(--card); border:1px solid #26324c; border-radius:12px;
    padding:8px 18px; font-size:13px; }
  .stat b { color:var(--accent); font-size:16px; margin-inline-start:6px; }
  .wrap { max-width:1240px; margin:0 auto; padding:0 20px; }

  /* نوار جستجو و فیلتر */
  .toolbar { display:flex; gap:10px; flex-wrap:wrap; align-items:center;
    margin:24px 0 14px; background:var(--card); border:1px solid #26324c;
    border-radius:14px; padding:12px 14px; }
  .toolbar input[type=search] { flex:1; min-width:220px; background:var(--bg);
    border:1px solid #26324c; color:var(--txt); border-radius:10px; padding:9px 14px;
    font-family:inherit; font-size:14px; }
  .toolbar input[type=search]:focus { outline:none; border-color:var(--accent); }
  .toolbar label.chk { display:inline-flex; align-items:center; gap:6px;
    font-size:13px; color:var(--muted); cursor:pointer; }
  .toolbar button { background:linear-gradient(90deg,var(--accent),var(--accent2));
    color:#fff; border:none; border-radius:10px; padding:9px 18px; font-family:inherit;
    font-size:13px; font-weight:600; cursor:pointer; }
  .toolbar a.reset { color:var(--muted); font-size:12.5px; text-decoration:none; padding:6px 10px; }
  .cats { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:20px; }
  .cat-chip { text-decoration:none; background:var(--card); border:1px solid #26324c;
    color:var(--muted); border-radius:999px; padding:5px 14px; font-size:12.5px; transition:.15s; }
  .cat-chip:hover { border-color:var(--accent); color:var(--txt); }
  .cat-chip.active { background:var(--accent); border-color:var(--accent); color:#fff; font-weight:600; }

  h2.sec { margin:28px 0 16px; font-size:19px; display:flex; align-items:center; gap:10px; }
  h2.sec::before { content:''; width:4px; height:22px; border-radius:4px;
    background:linear-gradient(180deg,var(--accent),var(--accent2)); }
  .grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(310px,1fr)); gap:20px; }
  .card { background:var(--card); border:1px solid #26324c; border-radius:var(--radius);
    overflow:hidden; transition:transform .2s,border-color .2s,box-shadow .2s;
    display:flex; flex-direction:column; }
  .card:hover { transform:translateY(-3px); border-color:var(--accent);
    box-shadow:0 12px 28px rgba(79,140,255,.14); }
  .main-media { position:relative; aspect-ratio:4/3; background:var(--card2); overflow:hidden; }
  .main-media img, .main-media video { width:100%; height:100%; object-fit:cover; display:block; }
  .main-media img { cursor:zoom-in; }
  .main-media .placeholder { width:100%; height:100%; display:flex; flex-direction:column;
    align-items:center; justify-content:center; gap:6px; font-size:38px; color:#4b5d82; }
  .main-media .placeholder small { font-size:12px; color:#6d80a6; }
  .badge-count { position:absolute; top:10px; inset-inline-start:10px; z-index:2;
    background:rgba(15,20,32,.85); backdrop-filter:blur(4px); border-radius:999px;
    padding:3px 12px; font-size:12px; }
  .badge-cat { position:absolute; top:10px; inset-inline-end:10px; z-index:2;
    background:rgba(79,140,255,.88); color:#fff; border-radius:999px;
    padding:2px 10px; font-size:11px; font-weight:600; }
  .thumbs { display:flex; gap:6px; padding:8px 10px 0; overflow-x:auto; }
  .thumbs .th { width:62px; height:46px; flex-shrink:0; border-radius:8px; overflow:hidden;
    cursor:pointer; border:2px solid transparent; background:var(--card2); position:relative;
    display:flex; align-items:center; justify-content:center; }
  .thumbs .th img { width:100%; height:100%; object-fit:cover; display:block; }
  .thumbs .th.active { border-color:var(--accent); }
  .thumbs .th .vid-ic { display:flex; align-items:center; justify-content:center;
    width:100%; height:100%; font-size:16px; color:#cfe0ff;
    background:linear-gradient(135deg,#1d2b49,#2a1f4b); }
  .card .body { padding:14px 16px 16px; display:flex; flex-direction:column; gap:8px; flex:1; }
  .card h3 { font-size:15px; line-height:1.5; word-break:break-word; }
  .card .desc { color:var(--muted); font-size:12.5px; }
  .meta { color:var(--muted); font-size:12px; display:flex; gap:10px; flex-wrap:wrap; }
  .tags { display:flex; flex-wrap:wrap; gap:6px; margin-top:auto; }
  .tag { background:#202c44; color:#9db4d8; border-radius:999px; padding:2px 10px; font-size:11px; }
  .actions { display:flex; gap:8px; margin-top:10px; flex-wrap:wrap; }
  .btn { display:inline-flex; align-items:center; gap:6px; text-decoration:none;
    border-radius:10px; padding:8px 14px; font-size:13px; font-weight:600; transition:filter .15s; }
  .btn:hover { filter:brightness(1.15); }
  .btn-dl { background:linear-gradient(90deg,var(--accent),var(--accent2)); color:#fff; }
  .btn-tg { background:#22304d; color:#a9c0e8; }

  .pager { display:flex; gap:8px; justify-content:center; align-items:center; margin:30px 0 10px; flex-wrap:wrap; }
  .pager a, .pager span { padding:7px 14px; border-radius:10px; text-decoration:none;
    font-size:13px; background:var(--card); border:1px solid #26324c; color:var(--txt); }
  .pager a:hover { border-color:var(--accent); }
  .pager span.cur { background:var(--accent); border-color:var(--accent); color:#fff; font-weight:700; }

  .msg-item { background:var(--card); border:1px solid #26324c; border-radius:14px;
    padding:12px; display:flex; flex-direction:column; gap:8px; }
  .msg-item .media-box { border-radius:10px; overflow:hidden; background:var(--card2);
    aspect-ratio:16/10; display:flex; align-items:center; justify-content:center; }
  .msg-item .media-box img, .msg-item .media-box video { width:100%; height:100%;
    object-fit:cover; display:block; }
  .msg-item .file-ph { font-size:36px; color:#7fa3e8; text-align:center; }
  .msg-item h4 { font-size:13.5px; font-weight:600; padding:0 4px; word-break:break-word; }
  .msg-item .meta { padding:0 4px 4px; }

  /* لایت‌باکس */
  .lb { position:fixed; inset:0; background:rgba(7,10,18,.92); display:none;
    align-items:center; justify-content:center; z-index:999; padding:20px; cursor:zoom-out; }
  .lb.open { display:flex; }
  .lb img { max-width:95vw; max-height:92vh; border-radius:12px; box-shadow:0 20px 60px rgba(0,0,0,.6); }

  footer { text-align:center; color:var(--muted); font-size:12px; margin-top:46px; }
  @media (max-width:640px) { .hero h1 { font-size:22px; } .grid { grid-template-columns:1fr; } }
</style>
</head>
<body>

<div class="hero">
  <h1>🖨️ گالری مدل‌های سه‌بعدی</h1>
  <p>آرشیو خودکار محصولات کانال تلگرام — عنوان، توضیح و دسته‌بندی هوشمند</p>
  <div class="stats">
    <div class="stat">📦 محصولات <b><?= count($allCards) ?></b></div>
    <div class="stat">💬 کل پست‌ها <b><?= count($rows) ?></b></div>
    <?php if ($q !== '' || $activeCat !== '' || $onlyWithFile): ?>
      <div class="stat">🔎 نتایج فیلتر <b><?= $totalFiltered ?></b></div>
    <?php endif; ?>
  </div>
  <a class="logout-btn" href="?logout=1">🔒 خروج از گالری خصوصی</a>
</div>

<div class="wrap">

  <form class="toolbar" method="get" action="">
    <input type="search" name="q" value="<?= h($q) ?>" placeholder="جستجو در عنوان، توضیحات، تگ یا نام فایل...">
    <?php if ($activeCat !== ''): ?>
      <input type="hidden" name="cat" value="<?= h($activeCat) ?>">
    <?php endif; ?>
    <?php if ($activeCh !== ''): ?>
      <input type="hidden" name="ch" value="<?= h($activeCh) ?>">
    <?php endif; ?>
    <label class="chk">
      <input type="checkbox" name="files" value="1" <?= $onlyWithFile ? 'checked' : '' ?>>
      فقط دارای فایل دانلودی
    </label>
    <button type="submit">🔍 جستجو</button>
    <?php if ($q !== '' || $activeCat !== '' || $activeCh !== '' || $onlyWithFile): ?>
      <a class="reset" href="?">پاک کردن فیلتر ✕</a>
    <?php endif; ?>
  </form>

  <?php if (count($channels) > 1): ?>
  <div class="cats" style="margin-bottom:10px;">
    <a class="cat-chip <?= $activeCh === '' ? 'active' : '' ?>" href="<?= h(page_url(1, $q, $activeCat, $onlyWithFile, '')) ?>">📢 همه کانال‌ها (<?= count($allCards) ?>)</a>
    <?php foreach ($channels as $chName => $chCnt): ?>
      <a class="cat-chip <?= $activeCh === $chName ? 'active' : '' ?>" href="<?= h(page_url(1, $q, $activeCat, $onlyWithFile, $chName)) ?>">
        @<?= h($chName) ?> (<?= $chCnt ?>)
      </a>
    <?php endforeach; ?>
  </div>
  <?php endif; ?>

  <?php if (count($categories) > 1): ?>
  <div class="cats">
    <a class="cat-chip <?= $activeCat === '' ? 'active' : '' ?>" href="<?= h(page_url(1, $q, '', $onlyWithFile, $activeCh)) ?>">همه (<?= count($allCards) ?>)</a>
    <?php foreach ($categories as $catName => $catCnt): ?>
      <a class="cat-chip <?= $activeCat === $catName ? 'active' : '' ?>" href="<?= h(page_url(1, $q, $catName, $onlyWithFile, $activeCh)) ?>">
        <?= h($catName) ?> (<?= $catCnt ?>)
      </a>
    <?php endforeach; ?>
  </div>
  <?php endif; ?>

<?php if ($pageCards): ?>
  <h2 class="sec">📦 محصولات (صفحه <?= $page ?> از <?= $totalPages ?>)</h2>
  <div class="grid">
  <?php foreach ($pageCards as $card):
      $visuals = $card['visuals'];
      $cover = null; $coverIdx = 0;
      foreach ($visuals as $i => $m) {
          if ($m['has_media'] === 'photo' && !is_gif($m)) { $cover = $m; $coverIdx = $i; break; }
      }
      if ($cover === null && $visuals) { $cover = $visuals[0]; $coverIdx = 0; }
      $hash = $card['hash'];
      $file = $card['file'];
  ?>
    <div class="card">
      <div class="main-media" id="main-<?= $hash ?>">
        <?php if ($cover): ?>
          <?php if (is_video($cover)): ?>
            <video src="<?= h($cover['media_url']) ?>" controls preload="none"></video>
          <?php else: ?>
            <img src="<?= h($cover['media_url']) ?>" alt="<?= h($card['title']) ?>" loading="lazy"
                 onclick="openLightbox(this.src)" onerror="handleImgErr(this)">
          <?php endif; ?>
        <?php else: ?>
          <div class="placeholder">📦<small>بدون پیش‌نمایش</small></div>
        <?php endif; ?>
        <span class="badge-count"><?= count($visuals) ?> رسانه</span>
        <span class="badge-cat"><?= h($card['cat']) ?></span>
      </div>
      <?php if (count($visuals) > 1): ?>
      <div class="thumbs">
        <?php foreach ($visuals as $i => $m): ?>
          <div class="th <?= $i === $coverIdx ? 'active' : '' ?>"
               onclick="swapMedia('<?= $hash ?>', <?= $i ?>, this)">
            <?php if (is_video($m)): ?>
              <span class="vid-ic" title="ویدئو">▶</span>
            <?php else: ?>
              <img src="<?= h($m['media_url']) ?>" loading="lazy" alt="" onerror="this.style.display='none'">
            <?php endif; ?>
          </div>
        <?php endforeach; ?>
      </div>
      <?php endif; ?>
      <div class="body">
        <h3><?= h($card['title']) ?></h3>
        <?php if ($card['desc']): ?><div class="desc"><?= h($card['desc']) ?></div><?php endif; ?>
        <div class="meta">
          <span>#<?= h($card['newest']) ?></span>
          <?php if (count($channels) > 1): ?><span dir="ltr">@<?= h($card['channel']) ?></span><?php endif; ?>
          <?php if ($file): ?><span>📎 <?= h(mb_substr((string)$file['media_name'] ?: 'فایل محصول', 0, 34)) ?></span><?php endif; ?>
        </div>
        <?php if ($card['tags']): ?>
        <div class="tags"><?php foreach ($card['tags'] as $tg): ?><span class="tag"><?= h($tg) ?></span><?php endforeach; ?></div>
        <?php endif; ?>
        <div class="actions">
          <?php if ($file && !empty($file['media_url'])): ?>
            <a class="btn btn-dl" href="<?= h($file['media_url']) ?>" download>⬇ دانلود فایل</a>
          <?php endif; ?>
          <a class="btn btn-tg" href="https://t.me/<?= h($card['channel']) ?>/<?= h($card['newest']) ?>" target="_blank" rel="noopener">تلگرام ↗</a>
        </div>
      </div>
    </div>
  <?php endforeach; ?>
  </div>

  <?php if ($totalPages > 1): ?>
  <div class="pager">
    <?php if ($page > 1): ?>
      <a href="<?= h(page_url($page - 1, $q, $activeCat, $onlyWithFile, $activeCh)) ?>">← صفحه قبل</a>
    <?php endif; ?>
    <?php
      $startP = max(1, $page - 2);
      $endP = min($totalPages, $page + 2);
      for ($p = $startP; $p <= $endP; $p++):
    ?>
      <?php if ($p === $page): ?>
        <span class="cur"><?= $p ?></span>
      <?php else: ?>
        <a href="<?= h(page_url($p, $q, $activeCat, $onlyWithFile, $activeCh)) ?>"><?= $p ?></a>
      <?php endif; ?>
    <?php endfor; ?>
    <?php if ($page < $totalPages): ?>
      <a href="<?= h(page_url($page + 1, $q, $activeCat, $onlyWithFile, $activeCh)) ?>">صفحه بعد →</a>
    <?php endif; ?>
  </div>
  <?php endif; ?>
<?php else: ?>
  <div style="text-align:center;padding:50px 20px;color:var(--muted);">هیچ محصولی با این فیلتر پیدا نشد.</div>
<?php endif; ?>

<?php if ($ungrouped && $page === 1 && $q === '' && $activeCat === '' && $activeCh === ''): ?>
  <h2 class="sec">🗂 سایر رسانه‌ها (<?= count($ungrouped) ?>)</h2>
  <div class="grid">
  <?php foreach (array_slice($ungrouped, 0, 12) as $m): ?>
    <div class="msg-item">
      <div class="media-box">
        <?php if (is_video($m)): ?>
          <video src="<?= h($m['media_url']) ?>" controls preload="none"></video>
        <?php elseif (is_archive_file($m)): ?>
          <div class="file-ph">📦<div style="font-size:12px;color:var(--muted);margin-top:4px"><?= h(strtoupper(pathinfo((string)$m['media_name'], PATHINFO_EXTENSION) ?: 'FILE')) ?></div></div>
        <?php else: ?>
          <img src="<?= h($m['media_url']) ?>" loading="lazy" alt="" onclick="openLightbox(this.src)" onerror="handleImgErr(this)">
        <?php endif; ?>
      </div>
      <h4><?= h(mb_substr(trim((string)$m['title'] ?: (string)$m['media_name'] ?: 'بدون عنوان'), 0, 60)) ?></h4>
      <div class="meta">
        <span>#<?= h($m['id']) ?></span>
        <a href="<?= h($m['media_url']) ?>" download style="color:var(--accent)">⬇ دانلود</a>
      </div>
    </div>
  <?php endforeach; ?>
  </div>
<?php endif; ?>

<footer>داده‌ها از آرشیو خودکار کانال تلگرام — آخرین به‌روزرسانی: <?= date('Y/m/d H:i') ?></footer>

</div>

<div class="lb" id="lightbox" onclick="this.classList.remove('open')">
  <img id="lb-img" src="" alt="">
</div>

<script>
window.__vis = {};
<?php foreach ($pageCards as $card):
      $arr = array_map(function ($m) {
          return ['url' => $m['media_url'], 'video' => is_video($m)];
      }, $card['visuals']);
?>
window.__vis['<?= $card['hash'] ?>'] = <?= json_encode($arr, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE) ?>;
<?php endforeach; ?>

function handleImgErr(img) {
  const box = img.parentElement;
  if (!box) return;
  img.remove();
  if (!box.querySelector('.placeholder')) {
    const ph = document.createElement('div');
    ph.className = 'placeholder';
    ph.innerHTML = '🖼️<small>تصویر در دسترس نیست</small>';
    box.prepend(ph);
  }
}

function openLightbox(src) {
  if (!src) return;
  document.getElementById('lb-img').src = src;
  document.getElementById('lightbox').classList.add('open');
}

function swapMedia(hash, idx, thEl) {
  const main = document.getElementById('main-' + hash);
  const item = (window.__vis[hash] || [])[idx];
  if (!item || !main) return;
  main.querySelectorAll('img, video, .placeholder').forEach(function (el) { el.remove(); });
  let el;
  if (item.video) {
    el = document.createElement('video');
    el.src = item.url;
    el.controls = true;
    el.preload = 'metadata';
  } else {
    el = document.createElement('img');
    el.src = item.url;
    el.loading = 'lazy';
    el.onclick = function () { openLightbox(item.url); };
    el.onerror = function () { handleImgErr(el); };
  }
  main.prepend(el);
  thEl.parentElement.querySelectorAll('.th').forEach(function (t) { t.classList.remove('active'); });
  thEl.classList.add('active');
}
</script>
</body>
</html>
