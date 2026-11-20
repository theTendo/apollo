<?php

declare(strict_types=1);

// Run inside the Ampache container. Database connection settings stay in this process.
$marker = 'CONCERT_RADAR_CATALOG=';
$configFiles = [
    '/var/www/config/ampache.cfg.php',
    '/var/www/html/config/ampache.cfg.php',
];
$config = false;
foreach ($configFiles as $configFile) {
    if (is_readable($configFile)) {
        $config = parse_ini_file($configFile, false, INI_SCANNER_RAW);
        break;
    }
}

if ($config === false || empty($config['database_name']) || empty($config['database_username'])) {
    echo $marker, '{"error":"Cannot read Ampache database configuration inside the container."}', PHP_EOL;
    exit(1);
}

try {
    $host = ($config['database_hostname'] ?? '') ?: 'localhost';
    $port = (int) ($config['database_port'] ?? 3306) ?: 3306;
    $databaseName = $config['database_name'];
    $server = str_starts_with($host, '/') ? "unix_socket=$host" : "host=$host;port=$port";
    $database = new PDO(
        "mysql:$server;dbname=$databaseName;charset=utf8mb4",
        $config['database_username'],
        $config['database_password'] ?? '',
        [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION, PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC]
    );
    $database->exec('START TRANSACTION READ ONLY');
    $artists = $database->query(
        "SELECT id, TRIM(CONCAT_WS(' ', TRIM(prefix), TRIM(name))) AS name, mbid FROM artist ORDER BY id"
    )->fetchAll();
    $genres = $database->query('SELECT name FROM tag ORDER BY id')->fetchAll();
    $database->exec('ROLLBACK');
    echo $marker, json_encode(['artist' => $artists, 'genre' => $genres], JSON_THROW_ON_ERROR), PHP_EOL;
} catch (Throwable) {
    echo $marker, '{"error":"Cannot read artist and genre tables in the Ampache database."}', PHP_EOL;
    exit(1);
}
