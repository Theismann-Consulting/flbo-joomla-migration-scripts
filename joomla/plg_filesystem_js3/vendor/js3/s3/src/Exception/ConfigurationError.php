<?php
/**
 * Akeeba Engine
 *
 * @package   akeebaengine
 * @copyright Copyright (c)2006-2026 Nicholas K. Dionysopoulos / Akeeba Ltd
 * @license   GNU General Public License version 3, or later
 */

namespace Js3\Vendor\S3\Exception;

// Protection against direct access
defined('_JEXEC') || die();

use RuntimeException;

/**
 * Configuration error
 */
abstract class ConfigurationError extends RuntimeException
{

}
