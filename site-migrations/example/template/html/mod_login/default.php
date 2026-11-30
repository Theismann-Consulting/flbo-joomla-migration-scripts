<?php
/* Example login form (Cassiopeia child "example"): the club's compact look with icon boxes on the left,
   a small "Log in" button and the links in the old order. No show-password toggle and no passwordless
   button. Built on Bootstrap 5 classes; styled in media/css/user.css (.example-login). */
defined('_JEXEC') or die;

use Joomla\CMS\Component\ComponentHelper;
use Joomla\CMS\HTML\HTMLHelper;
use Joomla\CMS\Language\Text;
use Joomla\CMS\Plugin\PluginHelper;
use Joomla\CMS\Router\Route;

$app->getDocument()->getWebAssetManager()->useScript('core')->useScript('keepalive');
$usersConfig = ComponentHelper::getParams('com_users');
$id = (int) $module->id;
?>
<form id="login-form-<?php echo $id; ?>" class="mod-login example-login" action="<?php echo Route::_('index.php', true); ?>" method="post">
    <?php if ($params->get('pretext')) : ?>
        <div class="mod-login__pretext pretext"><p><?php echo $params->get('pretext'); ?></p></div>
    <?php endif; ?>
    <div class="mod-login__userdata userdata">
        <div class="input-group">
            <span class="input-group-text" title="<?php echo Text::_('MOD_LOGIN_VALUE_USERNAME'); ?>"><span class="icon-user" aria-hidden="true"></span></span>
            <label for="modlgn-username-<?php echo $id; ?>" class="visually-hidden"><?php echo Text::_('MOD_LOGIN_VALUE_USERNAME'); ?></label>
            <input id="modlgn-username-<?php echo $id; ?>" type="text" name="username" class="form-control" autocomplete="username"
                   placeholder="<?php echo Text::_('MOD_LOGIN_VALUE_USERNAME'); ?>">
        </div>
        <div class="input-group">
            <span class="input-group-text" title="<?php echo Text::_('JGLOBAL_PASSWORD'); ?>"><span class="icon-lock" aria-hidden="true"></span></span>
            <label for="modlgn-passwd-<?php echo $id; ?>" class="visually-hidden"><?php echo Text::_('JGLOBAL_PASSWORD'); ?></label>
            <input id="modlgn-passwd-<?php echo $id; ?>" type="password" name="password" class="form-control" autocomplete="current-password"
                   placeholder="<?php echo Text::_('JGLOBAL_PASSWORD'); ?>">
        </div>
        <?php if (PluginHelper::isEnabled('system', 'remember')) : ?>
            <div class="form-check">
                <input id="modlgn-remember-<?php echo $id; ?>" type="checkbox" name="remember" class="form-check-input" value="yes">
                <label for="modlgn-remember-<?php echo $id; ?>" class="form-check-label"><?php echo Text::_('MOD_LOGIN_REMEMBER_ME'); ?></label>
            </div>
        <?php endif; ?>
        <button type="submit" name="Submit" class="btn btn-primary"><?php echo Text::_('JLOGIN'); ?></button>
        <ul>
            <?php if ($usersConfig->get('allowUserRegistration')) : ?>
                <li><a href="<?php echo Route::_('index.php?option=com_users&view=registration'); ?>"><?php echo Text::_('MOD_LOGIN_REGISTER'); ?>
                    <span class="icon-chevron-right" aria-hidden="true"></span></a></li>
            <?php endif; ?>
            <li><a href="<?php echo Route::_('index.php?option=com_users&view=remind'); ?>"><?php echo Text::_('MOD_LOGIN_FORGOT_YOUR_USERNAME'); ?></a></li>
            <li><a href="<?php echo Route::_('index.php?option=com_users&view=reset'); ?>"><?php echo Text::_('MOD_LOGIN_FORGOT_YOUR_PASSWORD'); ?></a></li>
        </ul>
        <input type="hidden" name="option" value="com_users">
        <input type="hidden" name="task" value="user.login">
        <input type="hidden" name="return" value="<?php echo $return; ?>">
        <?php echo HTMLHelper::_('form.token'); ?>
    </div>
    <?php if ($params->get('posttext')) : ?>
        <div class="mod-login__posttext posttext"><p><?php echo $params->get('posttext'); ?></p></div>
    <?php endif; ?>
</form>
