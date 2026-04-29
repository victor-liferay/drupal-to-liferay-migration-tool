#!/usr/bin/env bash
# setup.sh — Instala Drupal + JSON:API + datos de muestra via Drush.
# Ejecutar UNA VEZ después de que el stack esté levantado:
#   docker compose exec drupal bash /var/www/html/setup.sh
set -euo pipefail

SITE_NAME="Migration Sandbox"
ADMIN_USER="admin"
ADMIN_PASS="admin"
ADMIN_MAIL="admin@sandbox.local"
DB_URL="mysql://drupal:drupal@db/drupal"

echo "==> Instalando Drush..."
cd /var/www/html
composer require drush/drush --no-interaction -q

echo "==> Instalando Drupal (standard profile)..."
vendor/bin/drush site:install standard \
  --db-url="$DB_URL" \
  --site-name="$SITE_NAME" \
  --account-name="$ADMIN_USER" \
  --account-pass="$ADMIN_PASS" \
  --account-mail="$ADMIN_MAIL" \
  --yes

echo "==> Habilitando JSON:API y modulos necesarios..."
vendor/bin/drush pm:enable \
  jsonapi serialization jsonapi_extras \
  taxonomy menu_link_content media media_library \
  --yes

echo "==> Configurando JSON:API en modo permisivo (lectura sin autenticacion)..."
vendor/bin/drush config:set jsonapi.settings read_only false --yes || true

echo "==> Creando vocabularios de taxonomia..."
vendor/bin/drush php:eval "
  \Drupal\taxonomy\Entity\Vocabulary::create([
    'vid' => 'tags', 'name' => 'Tags', 'description' => 'General tags',
  ])->save();
  \Drupal\taxonomy\Entity\Vocabulary::create([
    'vid' => 'categories', 'name' => 'Categories', 'description' => 'Content categories',
  ])->save();
  echo 'Vocabularies created.' . PHP_EOL;
"

echo "==> Creando terminos jerarquicos..."
vendor/bin/drush php:eval "
  \$tech = \Drupal\taxonomy\Entity\Term::create(['vid'=>'tags','name'=>'Technology'])->save();
  \$web  = \Drupal\taxonomy\Entity\Term::create(['vid'=>'tags','name'=>'Web',
    'parent'=>[\Drupal\taxonomy\Entity\Term::load(1)->id()]])->save();
  \$php  = \Drupal\taxonomy\Entity\Term::create(['vid'=>'tags','name'=>'PHP',
    'parent'=>[\Drupal\taxonomy\Entity\Term::load(2)->id()]])->save();
  \$news = \Drupal\taxonomy\Entity\Term::create(['vid'=>'tags','name'=>'News'])->save();
  \$cat1 = \Drupal\taxonomy\Entity\Term::create(['vid'=>'categories','name'=>'Articles'])->save();
  echo 'Terms created.' . PHP_EOL;
"

echo "==> Creando usuarios con roles..."
vendor/bin/drush user:create editor1 --mail=editor1@sandbox.local --password=Editor1pass
vendor/bin/drush user:role:add editor editor1

vendor/bin/drush user:create author1 --mail=author1@sandbox.local --password=Author1pass

echo "==> Creando articulos de prueba..."
vendor/bin/drush php:eval "
  for (\$i = 1; \$i <= 5; \$i++) {
    \Drupal\node\Entity\Node::create([
      'type'  => 'article',
      'title' => 'Test Article ' . \$i,
      'body'  => ['value' => '<p>Body of article ' . \$i . '</p>', 'format' => 'basic_html'],
      'status' => 1,
      'uid'   => 1,
      'field_tags' => [['target_id' => \$i]],
    ])->save();
  }
  echo '5 articles created.' . PHP_EOL;
"

echo "==> Creando paginas basicas..."
vendor/bin/drush php:eval "
  foreach (['About', 'Contact', 'Privacy Policy'] as \$title) {
    \Drupal\node\Entity\Node::create([
      'type'   => 'page',
      'title'  => \$title,
      'body'   => ['value' => '<p>' . \$title . ' page content.</p>', 'format' => 'basic_html'],
      'status' => 1,
      'uid'    => 1,
    ])->save();
  }
  echo 'Pages created.' . PHP_EOL;
"

echo "==> Creando menu links..."
vendor/bin/drush php:eval "
  \$home = \Drupal\menu_link_content\Entity\MenuLinkContent::create([
    'title' => 'Home', 'link' => ['uri' => 'internal:/'],
    'menu_name' => 'main', 'weight' => 0,
  ])->save();
  \Drupal\menu_link_content\Entity\MenuLinkContent::create([
    'title' => 'About', 'link' => ['uri' => 'internal:/about'],
    'menu_name' => 'main', 'weight' => 1,
  ])->save();
  \Drupal\menu_link_content\Entity\MenuLinkContent::create([
    'title' => 'Blog', 'link' => ['uri' => 'internal:/blog'],
    'menu_name' => 'main', 'weight' => 2,
  ])->save();
  \Drupal\menu_link_content\Entity\MenuLinkContent::create([
    'title' => 'Latest Posts', 'link' => ['uri' => 'internal:/blog/latest'],
    'menu_name' => 'main', 'weight' => 0,
    'parent' => 'menu_link_content:' . \Drupal\menu_link_content\Entity\MenuLinkContent::load(3)->uuid(),
  ])->save();
  echo 'Menu links created.' . PHP_EOL;
"

echo ""
echo "======================================================"
echo " Drupal sandbox listo en http://localhost:8888"
echo " Admin: $ADMIN_USER / $ADMIN_PASS"
echo " JSON:API: http://localhost:8888/jsonapi/"
echo "======================================================"
