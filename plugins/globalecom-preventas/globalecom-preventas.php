<?php
/**
 * Plugin Name: Globalecom Preventas
 * Description: Campo «Fecha fin de preventa» en el producto, pausa automática diaria de las preventas vencidas (sin stock y sin compras; el producto sigue publicado), mail resumen, registro, columna y filtro en Productos, y carga inicial revisable desde la descripción corta. Arranca en MODO PRUEBA: no cambia nada hasta que se active.
 * Version: 1.0.0
 * Author: Global Electronics
 * Requires at least: 6.0
 * Requires PHP: 7.4
 * WC requires at least: 7.0
 * Text Domain: globalecom-preventas
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

define( 'GP_VERSION', '1.0.0' );
define( 'GP_FILE', __FILE__ );
define( 'GP_DIR', plugin_dir_path( __FILE__ ) );

// Metadatos y opciones (todas con prefijo propio: no toca nada del resto del sitio).
define( 'GP_META_FECHA', '_gp_fecha_fin_preventa' );   // YYYY-MM-DD
define( 'GP_META_PAUSADA', '_gp_pausada_fecha' );      // YYYY-MM-DD en que la pausó el plugin
define( 'GP_META_PREVIO', '_gp_estado_previo' );       // estado de stock antes de pausar (para poder revertir a mano)
define( 'GP_OPT_MODO', 'gp_modo' );                    // 'prueba' (por defecto) | 'activo'
define( 'GP_OPT_MAIL', 'gp_mail_destino' );
define( 'GP_OPT_REGISTRO', 'gp_registro' );            // últimos movimientos (tope GP_REGISTRO_MAX)
define( 'GP_OPT_SIMULACION', 'gp_ultima_simulacion' ); // lo que la tarea habría pausado (modo prueba)
define( 'GP_HOOK_CRON', 'gp_pausar_preventas_diario' );
define( 'GP_TZ', 'America/Argentina/Buenos_Aires' );
define( 'GP_REGISTRO_MAX', 1000 );

require_once GP_DIR . 'includes/class-gp-parser.php';
require_once GP_DIR . 'includes/class-gp-campo.php';
require_once GP_DIR . 'includes/class-gp-pausa.php';
require_once GP_DIR . 'includes/class-gp-listado.php';
require_once GP_DIR . 'includes/class-gp-admin.php';

/** Fecha de hoy (Y-m-d) en hora Argentina, sea cual sea la zona del sitio. */
function gp_hoy() {
	$d = new DateTime( 'now', new DateTimeZone( GP_TZ ) );
	return $d->format( 'Y-m-d' );
}

/** Próximo 00:05 hora Argentina, como timestamp UTC. */
function gp_proximo_0005() {
	$tz  = new DateTimeZone( GP_TZ );
	$d   = new DateTime( 'today 00:05', $tz );
	if ( $d->getTimestamp() <= time() ) {
		$d->modify( '+1 day' );
	}
	return $d->getTimestamp();
}

function gp_programar_cron() {
	if ( ! wp_next_scheduled( GP_HOOK_CRON ) ) {
		wp_schedule_event( gp_proximo_0005(), 'daily', GP_HOOK_CRON );
	}
}

register_activation_hook( GP_FILE, function () {
	if ( false === get_option( GP_OPT_MODO, false ) ) {
		add_option( GP_OPT_MODO, 'prueba' ); // seguro por defecto
	}
	gp_programar_cron();
} );

register_deactivation_hook( GP_FILE, function () {
	wp_clear_scheduled_hook( GP_HOOK_CRON );
} );

add_action( 'plugins_loaded', function () {
	if ( ! class_exists( 'WooCommerce' ) ) {
		add_action( 'admin_notices', function () {
			echo '<div class="notice notice-error"><p>Globalecom Preventas necesita WooCommerce activo.</p></div>';
		} );
		return;
	}
	GP_Campo::iniciar();
	GP_Pausa::iniciar();
	GP_Listado::iniciar();
	GP_Admin::iniciar();
	// Si alguien limpió el cron, se vuelve a programar (solo se revisa en el admin).
	add_action( 'admin_init', 'gp_programar_cron' );
} );
