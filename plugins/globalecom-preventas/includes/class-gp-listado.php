<?php
if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

/** Productos > Todos: columna «Fin de preventa» (vencidas en rojo), orden por esa columna y filtro «Solo preventas». */
class GP_Listado {

	public static function iniciar() {
		add_filter( 'manage_edit-product_columns', array( __CLASS__, 'columnas' ), 20 );
		add_action( 'manage_product_posts_custom_column', array( __CLASS__, 'celda' ), 10, 2 );
		add_filter( 'manage_edit-product_sortable_columns', array( __CLASS__, 'ordenables' ) );
		add_action( 'restrict_manage_posts', array( __CLASS__, 'selector' ), 20 );
		add_action( 'pre_get_posts', array( __CLASS__, 'consulta' ) );
		add_filter( 'posts_where', array( __CLASS__, 'donde' ), 10, 2 );
		add_action( 'admin_head', array( __CLASS__, 'css' ) );
	}

	public static function columnas( $cols ) {
		$nuevo = array();
		foreach ( $cols as $k => $v ) {
			$nuevo[ $k ] = $v;
			if ( 'price' === $k ) {
				$nuevo['gp_fin'] = 'Fin de preventa';
			}
		}
		if ( ! isset( $nuevo['gp_fin'] ) ) {
			$nuevo['gp_fin'] = 'Fin de preventa';
		}
		return $nuevo;
	}

	public static function celda( $col, $post_id ) {
		if ( 'gp_fin' !== $col ) {
			return;
		}
		$f = (string) get_post_meta( $post_id, GP_META_FECHA, true );
		if ( '' === $f ) {
			echo '<span aria-hidden="true">–</span>';
			return;
		}
		$ts   = strtotime( $f . ' 12:00:00 UTC' );
		$txt  = esc_html( gmdate( 'd/m/Y', $ts ) );
		$venc = $f < gp_hoy();
		if ( $venc ) {
			echo '<strong class="gp-vencida">' . $txt . '</strong><br><small class="gp-vencida">' . ( get_post_meta( $post_id, GP_META_PAUSADA, true ) ? 'vencida · pausada' : 'vencida' ) . '</small>';
		} else {
			echo $txt; // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped
		}
	}

	public static function ordenables( $cols ) {
		$cols['gp_fin'] = 'gp_fin';
		return $cols;
	}

	public static function selector( $post_type ) {
		if ( 'product' !== $post_type ) {
			return;
		}
		$v = isset( $_GET['gp_preventa'] ) ? sanitize_key( wp_unslash( $_GET['gp_preventa'] ) ) : ''; // phpcs:ignore WordPress.Security.NonceVerification.Recommended
		echo '<select name="gp_preventa"><option value="">Todas las preventas y no preventas</option>';
		foreach ( array( 'si' => 'Solo preventas', 'vencidas' => 'Preventas vencidas', 'sin_fecha' => 'Preventas sin fecha cargada' ) as $k => $l ) {
			echo '<option value="' . esc_attr( $k ) . '"' . selected( $v, $k, false ) . '>' . esc_html( $l ) . '</option>';
		}
		echo '</select>';
	}

	private static function activo() {
		return isset( $_GET['gp_preventa'] ) && in_array( sanitize_key( wp_unslash( $_GET['gp_preventa'] ) ), array( 'si', 'vencidas', 'sin_fecha' ), true ); // phpcs:ignore WordPress.Security.NonceVerification.Recommended
	}

	public static function consulta( $q ) {
		if ( ! is_admin() || ! $q->is_main_query() || 'product' !== $q->get( 'post_type' ) ) {
			return;
		}
		if ( self::activo() ) {
			$q->set( 'gp_filtro', sanitize_key( wp_unslash( $_GET['gp_preventa'] ) ) ); // phpcs:ignore WordPress.Security.NonceVerification.Recommended
		}
		if ( 'gp_fin' === $q->get( 'orderby' ) ) {
			$q->set( 'meta_key', GP_META_FECHA );
			$q->set( 'orderby', 'meta_value' );
		}
	}

	/** «Preventa» = tiene fecha cargada, o su descripción corta dice preventa / pre-venta (las que aún no tienen fecha). */
	public static function donde( $where, $q ) {
		global $wpdb;
		$f = $q->get( 'gp_filtro' );
		if ( ! $f ) {
			return $where;
		}
		$like  = '%' . $wpdb->esc_like( 'preventa' ) . '%';
		$like2 = '%' . $wpdb->esc_like( 'pre-venta' ) . '%';
		$tiene = $wpdb->prepare( "EXISTS (SELECT 1 FROM {$wpdb->postmeta} gpm WHERE gpm.post_id = {$wpdb->posts}.ID AND gpm.meta_key = %s AND gpm.meta_value <> '')", GP_META_FECHA );
		$venc  = $wpdb->prepare( "EXISTS (SELECT 1 FROM {$wpdb->postmeta} gpv WHERE gpv.post_id = {$wpdb->posts}.ID AND gpv.meta_key = %s AND gpv.meta_value <> '' AND gpv.meta_value < %s)", GP_META_FECHA, gp_hoy() );
		$texto = $wpdb->prepare( "({$wpdb->posts}.post_excerpt LIKE %s OR {$wpdb->posts}.post_excerpt LIKE %s)", $like, $like2 );
		if ( 'vencidas' === $f ) {
			return $where . " AND $venc";
		}
		if ( 'sin_fecha' === $f ) {
			return $where . " AND $texto AND NOT $tiene";
		}
		return $where . " AND ( $tiene OR $texto )";
	}

	public static function css() {
		$s = get_current_screen();
		if ( $s && 'edit-product' === $s->id ) {
			echo '<style>.column-gp_fin{width:110px}.gp-vencida{color:#b32d2e}</style>';
		}
	}
}
