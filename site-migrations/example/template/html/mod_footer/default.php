<?php
/* Example footer line (Cassiopeia child "example"): "© <site name> <year>", as the former template printed it. */
defined('_JEXEC') or die;

use Joomla\CMS\Factory;

$sitename = trim((string) Factory::getApplication()->get('sitename'));
?>
<div class="mod-footer example-footer">&copy; <?php echo htmlspecialchars($sitename, ENT_QUOTES, 'UTF-8'); ?> <?php echo date('Y'); ?></div>
