#!/usr/bin/env bash
set -Eeuo pipefail
php -r '$required=["bcmath","curl","gd","intl","mbstring","pdo_mysql","pdo_sqlite","sqlite3","openssl","tokenizer","xml","zip"]; foreach($required as $x) {if(!extension_loaded($x)) exit(1);} $db=new PDO("sqlite::memory:"); if($db->query("SELECT 1")->fetchColumn()!=1) exit(1); echo PHP_VERSION,"\n";'
composer --version
node --version
go version
pnpm --version
corepack enable
python3 -c 'import ast,pathlib; ast.parse(pathlib.Path("/opt/miraigrid/runtime/maintenance.py").read_text())'
docker buildx version
docker compose version
[[ -x /opt/miraigrid/playwright-package/node_modules/.bin/playwright ]]
node - <<'JS'
const {chromium} = require('/opt/miraigrid/playwright-package/node_modules/playwright');
(async () => {
  const browser = await chromium.launch({headless:true,args:['--no-sandbox']});
  const page = await browser.newPage();
  await page.setContent('<h1>Runner ready</h1>');
  if (await page.textContent('h1') !== 'Runner ready') throw Error('Browser smoke failed');
  await browser.close();
})();
JS
