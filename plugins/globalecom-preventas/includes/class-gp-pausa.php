<?php
if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

/** Tarea diaria que pausa las preventas vencidas + aviso en la tienda + registro + mail. */
class GP_Pausa {

	public static function iniciar() {
		add_action( GP_HOOK_CRON, array( __CLASS__, 'tarea' ) );
		add_filter( 'woocommerce_is_purchasable', array( __CLASS__, 'comprable' ), 20, 2 );
		add_action( 'woocommerce_single_product_summary', array( __CLASS__, 'aviso_ficha' ), 11 );
		add_action( 'woocommerce_after_shop_loop_item', array( __CLASS__, 'aviso_listado' ), 5 );
	}

	public static function modo() {
		return 'activo' === get_option( GP_OPT_MODO, 'prueba' ) ? 'activo' : 'prueba';
	}

	/** Lo que ejecuta WP-Cron cada día a las 00:05 (hora Argentina). */
	public static function tarea() {
		self::correr( false );
	}

	/** IDs de productos PUBLICADOS con fecha fin < hoy y que el plugin todavía no pausó. */
	public static function vencidos( $hoy ) {
		$q = new WP_Query( array(
			'post_type'      => 'product',
			'post_status'    => 'publish',
			'posts_per_page' => -1,
			'fields'         => 'ids',
			'no_found_rows'  => true,
			'meta_query'     => array(
				'relation' => 'AND',
				array( 'key' => GP_META_FECHA, 'value' => '', 'compare' => '!=' ),
				array( 'key' => GP_META_FECHA, 'value' => $hoy, 'compare' => '<', 'type' => 'DATE' ),
				array( 'key' => GP_META_PAUSADA, 'compare' => 'NOT EXISTS' ),
			),
		) );
		return array_map( 'intval', $q->posts );
	}

	/**
	 * @param bool $forzar_simulacion true = nunca cambia nada (botón «Simular ahora»).
	 * @return array{simulacion:bool, hoy:string, items:array, errores:array, mail:string}
	 */
	public static function correr( $forzar_simulacion ) {
		$hoy      = gp_hoy();
		$simular  = $forzar_simulacion || 'activo' !== self::modo();
		$items    = array();
		$errores  = array();
		foreach ( self::vencidos( $hoy ) as $id ) {
			$p = wc_get_product( $id );
			if ( ! $p ) {
				continue;
			}
			$fila = array(
				'id'     => $id,
				'nombre' => $p->get_name(),
				'sku'    => (string) $p->get_sku(),
				'fin'    => (string) $p->get_meta( GP_META_FECHA ),
				'editar' => (string) get_edit_post_link( $id, 'raw' ),
			);
			if ( $simular ) {
				$items[] = $fila;
				continue;
			}
			try {
				self::pausar( $p, $hoy );
				$items[] = $fila;
			} catch ( Throwable $e ) {
				$fila['error'] = $e->getMessage();
				$errores[]     = $fila;
			}
		}
		$res = array( 'simulacion' => $simular, 'hoy' => $hoy, 'items' => $items, 'errores' => $errores, 'mail' => '' );

		if ( $simular ) {
			$res['hora'] = current_time( 'mysql' );
			update_option( GP_OPT_SIMULACION, $res, false );
			return $res;
		}
		foreach ( $items as $f ) {
			self::registrar( $hoy, $f, 'pausada', '' );
		}
		foreach ( $errores as $f ) {
			self::registrar( $hoy, $f, 'error', $f['error'] );
		}
		if ( $items ) { // un solo mail, y solo si pausó algo
			$res['mail'] = self::mail( $hoy, $items, $errores );
		}
		return $res;
	}

	private static function pausar( $p, $hoy ) {
		$prev = array(
			'stock_status' => $p->get_stock_status(),
			'manage_stock' => $p->get_manage_stock(),
			'stock'        => $p->get_stock_quantity(),
			'backorders'   => $p->get_backorders(),
		);
		$p->update_meta_data( GP_META_PREVIO, wp_json_encode( $prev ) );
		$p->update_meta_data( GP_META_PAUSADA, $hoy );
		// Con «gestionar stock» activo WooCommerce recalcula el estado desde la cantidad: se desactiva para que «Sin stock» se mantenga.
		$p->set_manage_stock( false );
		$p->set_backorders( 'no' );
		$p->set_stock_status( 'outofstock' );
		$p->save(); // sigue publicado: no cambia post_status ni la URL
		if ( $p->is_type( 'variable' ) ) {
			foreach ( $p->get_children() as $vid ) {
				$v = wc_get_product( $vid );
				if ( $v ) {
					$v->set_manage_stock( false );
					$v->set_backorders( 'no' );
					$v->set_stock_status( 'outofstock' );
					$v->save();
				}
			}
			if ( class_exists( 'WC_Product_Variable' ) ) {
				WC_Product_Variable::sync( $p->get_id() );
			}
		}
	}

	public static function registrar( $hoy, $f, $tipo, $nota ) {
		$reg = get_option( GP_OPT_REGISTRO, array() );
		if ( ! is_array( $reg ) ) {
			$reg = array();
		}
		array_unshift( $reg, array(
			'fecha'  => $hoy,
			'hora'   => current_time( 'mysql' ),
			'id'     => $f['id'],
			'nombre' => $f['nombre'],
			'sku'    => $f['sku'],
			'fin'    => $f['fin'],
			'tipo'   => $tipo,
			'nota'   => $nota,
		) );
		update_option( GP_OPT_REGISTRO, array_slice( $reg, 0, GP_REGISTRO_MAX ), false );
	}

	private static function mail( $hoy, $items, $errores ) {
		$dest = sanitize_email( (string) get_option( GP_OPT_MAIL, '' ) );
		if ( ! $dest ) {
			$dest = sanitize_email( (string) get_option( 'admin_email' ) );
		}
		if ( ! $dest ) {
			return 'sin destinatario';
		}
		$l   = array();
		$l[] = 'Preventas pausadas automáticamente el ' . $hoy . ' (' . count( $items ) . '):';
		$l[] = '';
		foreach ( $items as $f ) {
			$l[] = '• ' . $f['nombre'] . ' — SKU: ' . ( '' !== $f['sku'] ? $f['sku'] : '(sin SKU)' ) . ' — fin de preventa: ' . $f['fin'];
			$l[] = '  Editar: ' . $f['editar'];
		}
		if ( $errores ) {
			$l[] = '';
			$l[] = 'No se pudieron pausar (' . count( $errores ) . '):';
			foreach ( $errores as $f ) {
				$l[] = '• ' . $f['nombre'] . ' — ' . $f['error'] . ' — ' . $f['editar'];
			}
		}
		$l[] = '';
		$l[] = 'Cada producto quedó «Sin stock», sin compras y publicado (la URL no cambia). Para reabrir una preventa, cambiá la «Fecha fin de preventa» y volvé a poner stock.';
		$ok = wp_mail( $dest, '[Globalecom] Preventas pausadas: ' . count( $items ) . ' (' . $hoy . ')', implode( "\n", $l ) );
		return $ok ? 'enviado a ' . $dest : 'falló el envío a ' . $dest;
	}

	/* ---- Tienda: bloquea compras y avisa ---- */

	private static function esta_pausada( $product ) {
		if ( ! $product ) {
			return false;
		}
		$id = $product->is_type( 'variation' ) ? $product->get_parent_id() : $product->get_id();
		return (bool) get_post_meta( $id, GP_META_PAUSADA, true );
	}

	public static function comprable( $ok, $product ) {
		return self::esta_pausada( $product ) ? false : $ok;
	}

	private static function aviso_html() {
		return '<div class="gp-preventa-finalizada" style="display:inline-block;margin:6px 0;padding:6px 12px;background:#fff3cd;color:#664d03;border:1px solid #ffecb5;border-radius:4px;font-weight:600;">Preventa finalizada</div>';
	}

	public static function aviso_ficha() {
		global $product;
		if ( self::esta_pausada( $product ) ) {
			echo self::aviso_html(); // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped
		}
	}

	public static function aviso_listado() {
		global $product;
		if ( self::esta_pausada( $product ) ) {
			echo self::aviso_html(); // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped
		}
	}
}
