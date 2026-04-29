#!/usr/bin/env bash
# seed.sh — Habilita módulos y crea datos de muestra.
# Requiere que Drupal ya esté instalado (via web o Drush).
# Ejecutar: docker compose cp seed.sh drupal:/tmp/seed.sh
#           docker compose exec drupal bash /tmp/seed.sh
set -euo pipefail

DRUPAL_ROOT="/opt/drupal"
DRUSH="$DRUPAL_ROOT/vendor/bin/drush"

echo "==> Instalando Drush en el proyecto..."
cd "$DRUPAL_ROOT"
composer require drush/drush --no-interaction -q 2>/dev/null || true

echo "==> Habilitando módulos JSON:API y media..."
$DRUSH pm:enable jsonapi serialization taxonomy menu_link_content media basic_auth --yes 2>/dev/null || true
$DRUSH config:set jsonapi.settings read_only false --yes 2>/dev/null || true

echo "==> Instalando y habilitando jsonapi_extras (meta.count)..."
cd "$DRUPAL_ROOT" && composer require drupal/jsonapi_extras --no-interaction -q 2>/dev/null || true
$DRUSH pm:enable jsonapi_extras --yes 2>/dev/null || true
$DRUSH config:set jsonapi_extras.settings include_count true --yes 2>/dev/null || true

echo "==> Creando vocabularios..."
$DRUSH php:eval "
  if (!\Drupal\taxonomy\Entity\Vocabulary::load('tags')) {
    \Drupal\taxonomy\Entity\Vocabulary::create(['vid'=>'tags','name'=>'Tags'])->save();
  }
  if (!\Drupal\taxonomy\Entity\Vocabulary::load('categories')) {
    \Drupal\taxonomy\Entity\Vocabulary::create(['vid'=>'categories','name'=>'Categories'])->save();
  }
  echo 'Vocabularies OK' . PHP_EOL;
"

echo "==> Creando terminos jerarquicos (padre -> hijo -> nieto)..."
$DRUSH php:eval "
  \$t = function(\$vid, \$name, \$parent_id = 0) {
    \$term = \Drupal\taxonomy\Entity\Term::create([
      'vid' => \$vid, 'name' => \$name,
    ]);
    if (\$parent_id) \$term->set('parent', \$parent_id);
    \$term->save();
    return \$term->id();
  };
  \$tech  = \$t('tags', 'Technology');
  \$web   = \$t('tags', 'Web', \$tech);
  \$php   = \$t('tags', 'PHP', \$web);
  \$news  = \$t('tags', 'News');
  \$art   = \$t('categories', 'Articles');
  \$tuto  = \$t('categories', 'Tutorials');
  echo \"Terms: tech=\$tech web=\$web php=\$php news=\$news\" . PHP_EOL;
"

echo "==> Creando roles y usuarios..."
$DRUSH php:eval "
  if (!\Drupal\user\Entity\Role::load('editor')) {
    \Drupal\user\Entity\Role::create(['id'=>'editor','label'=>'Editor'])->save();
  }
  if (!\Drupal\user\Entity\Role::load('author')) {
    \Drupal\user\Entity\Role::create(['id'=>'author','label'=>'Author'])->save();
  }
  echo 'Roles OK' . PHP_EOL;
" 2>/dev/null || true

$DRUSH user:create editor1 --mail=editor1@sandbox.local --password=Editor1pass 2>/dev/null || true
$DRUSH user:role:add editor editor1 2>/dev/null || true
$DRUSH user:create author1 --mail=author1@sandbox.local --password=Author1pass 2>/dev/null || true
$DRUSH user:role:add author author1 2>/dev/null || true

echo "==> Creando 5 articulos..."
$DRUSH php:eval "
  \$terms = \Drupal\taxonomy\Entity\Term::loadMultiple();
  \$tids = array_keys(\$terms);
  for (\$i = 1; \$i <= 5; \$i++) {
    \Drupal\node\Entity\Node::create([
      'type'   => 'article',
      'title'  => 'Test Article ' . \$i,
      'body'   => ['value'=>'<p>Body of article '.\$i.'</p>','format'=>'basic_html'],
      'status' => 1,
      'uid'    => 1,
      'field_tags' => array_slice(\$tids, 0, min(2, count(\$tids))),
    ])->save();
  }
  echo '5 articles created.' . PHP_EOL;
"

echo "==> Creando paginas basicas..."
$DRUSH php:eval "
  foreach (['About', 'Contact', 'Privacy Policy'] as \$title) {
    \Drupal\node\Entity\Node::create([
      'type'   => 'page',
      'title'  => \$title,
      'body'   => ['value'=>'<p>'.\$title.' page.</p>','format'=>'basic_html'],
      'status' => 1, 'uid' => 1,
    ])->save();
  }
  echo 'Pages created.' . PHP_EOL;
"

echo "==> Creando menu links (con jerarquia)..."
$DRUSH php:eval "
  \$home = \Drupal\menu_link_content\Entity\MenuLinkContent::create([
    'title'=>'Home','link'=>['uri'=>'internal:/'],
    'menu_name'=>'main','weight'=>0,
  ]);
  \$home->save();

  \$about = \Drupal\menu_link_content\Entity\MenuLinkContent::create([
    'title'=>'About','link'=>['uri'=>'internal:/about'],
    'menu_name'=>'main','weight'=>1,
  ]);
  \$about->save();

  \$blog = \Drupal\menu_link_content\Entity\MenuLinkContent::create([
    'title'=>'Blog','link'=>['uri'=>'internal:/blog'],
    'menu_name'=>'main','weight'=>2,
  ]);
  \$blog->save();

  \$sub = \Drupal\menu_link_content\Entity\MenuLinkContent::create([
    'title'=>'Latest Posts','link'=>['uri'=>'internal:/blog/latest'],
    'menu_name'=>'main','weight'=>0,
    'parent'=>'menu_link_content:'.\$blog->uuid(),
  ]);
  \$sub->save();

  echo 'Menu links created (Blog > Latest Posts).' . PHP_EOL;
"

echo ""
echo "======================================================"
echo " Sandbox listo."
echo " JSON:API:   http://localhost:8888/jsonapi/"
echo " Admin:      http://localhost:8888/user/login"
echo "             admin / admin"
echo "======================================================"
