<?php
/**
 * PSR-4 autoloader for the bundled S3 client (akeeba/s3 2.6.1, renamed to Js3\Vendor\S3).
 * Replaces Composer's generated autoloader so the plugin ships without Composer.
 *
 * @license GPLv3 or later
 */

defined('_JEXEC') || die;

spl_autoload_register(static function (string $class): void {
	$prefix = 'Js3\\Vendor\\S3\\';

	if (strncmp($class, $prefix, strlen($prefix)) !== 0)
	{
		return;
	}

	$file = __DIR__ . '/js3/s3/src/' . str_replace('\\', '/', substr($class, strlen($prefix))) . '.php';

	if (is_file($file))
	{
		require_once $file;
	}
});
