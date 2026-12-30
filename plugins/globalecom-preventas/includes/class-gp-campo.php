<?php
if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

/** Campo «Fecha fin de preventa» en Datos del producto > General, debajo del precio. Opcional. */
class GP_Campo {

	public static function iniciar() {
		add_action( 'woocommerce_product_options_pricing', array( __CLASS__, 'campo' ) );
		add_action( 'woocommerce_admin_process_product_object', array( __CLASS__, 'guardar' ) );
		add_action( 'admin_enqueue_scripts', array( __CLASS__, 'scripts' ) );
	}

	public static function campo() {
		global $product_object;
		$valor = $product_object ? (string) $product_object->get_meta( GP_META_FECHA ) : '';
		$extra = '';
		if ( $product_object && $product_object->get_meta( GP_META_PAUSADA ) ) {
			$extra = ' Pausada automáticamente el ' . esc_html( $product_object->get_meta( GP_META_PAUSADA ) ) . '.';
		}
		woocommerce_wp_text_input( array(
			'id'                => GP_META_FECHA,
			'label'             => 'Fecha fin de preventa',
			'value'             => $valor,
			'class'             => 'short gp-fecha',
			'placeholder'       => 'AAAA-MM-DD',
			'description'       => 'Opcional. Al día siguiente a esta fecha el producto pasa solo a «Sin stock» y sin compras (sigue publicado).' . $extra,
			'desc_tip'          => true,
			'custom_attributes' => array( 'maxlength' => 10, 'pattern' => '[0-9]{4}-(0[1-9]|1[012])-(0[1-9]|1[0-9]|2[0-9]|3[01])', 'autocomplete' => 'off' ),
		) );
	}

	public static function guardar( $product ) {
		// WooCommerce ya verificó el nonce del formulario del producto.
		$nuevo = isset( $_POST[ GP_META_FECHA ] ) ? sanitize_text_field( wp_unslash( $_POST[ GP_META_FECHA ] ) ) : null; // phpcs:ignore WordPress.Security.NonceVerification.Missing
		if ( null === $nuevo ) {
			return;
		}
		$nuevo = self::normalizar( $nuevo );
		if ( '' === $nuevo ) {
			$product->delete_meta_data( GP_META_FECHA );
		} else {
			$product->update_meta_data( GP_META_FECHA, $nuevo );
		}
		// Si se cambió la fecha a una futura (o se borró), deja de figurar como «pausada por el plugin».
		if ( $product->get_meta( GP_META_PAUSADA ) && ( '' === $nuevo || $nuevo >= gp_hoy() ) ) {
			$product->delete_meta_data( GP_META_PAUSADA );
		}
	}

	/** Devuelve YYYY-MM-DD válida o ''. */
	public static function normalizar( $txt ) {
		$txt = trim( (string) $txt );
		if ( ! preg_match( '/^(\d{4})-(\d{2})-(\d{2})$/', $txt, $m ) ) {
			return '';
		}
		return checkdate( (int) $m[2], (int) $m[3], (int) $m[1] ) ? $txt : '';
	}

	public static function scripts( $hook ) {
		if ( ! in_array( $hook, array( 'post.php', 'post-new.php' ), true ) || 'product' !== get_post_type() ) {
			return;
		}
		wp_enqueue_script( 'jquery-ui-datepicker' );
		if ( wp_style_is( 'jquery-ui-style', 'registered' ) ) {
			wp_enqueue_style( 'jquery-ui-style' );
		}
		wp_add_inline_script( 'jquery-ui-datepicker', "jQuery(function($){ $('.gp-fecha').datepicker({ dateFormat:'yy-mm-dd', numberOfMonths:1, showButtonPanel:true }); });" );
	}
}
