<?php
if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

/** Pantalla WooCommerce > Preventas: modo prueba/activo, simulación, registro y carga inicial (leer → revisar → aprobar). */
class GP_Admin {

	const CAP = 'manage_woocommerce';

	public static function iniciar() {
		add_action( 'admin_menu', array( __CLASS__, 'menu' ) );
		add_action( 'admin_post_gp_guardar', array( __CLASS__, 'guardar' ) );
		add_action( 'admin_post_gp_simular', array( __CLASS__, 'simular' ) );
		add_action( 'admin_post_gp_cargar', array( __CLASS__, 'cargar' ) );
	}

	public static function menu() {
		add_submenu_page( 'woocommerce', 'Preventas', 'Preventas', self::CAP, 'gp-preventas', array( __CLASS__, 'pagina' ) );
	}

	private static function volver( $args = array() ) {
		wp_safe_redirect( add_query_arg( array_merge( array( 'page' => 'gp-preventas' ), $args ), admin_url( 'admin.php' ) ) );
		exit;
	}

	private static function permiso( $accion ) {
		if ( ! current_user_can( self::CAP ) ) {
			wp_die( 'Sin permiso.', 403 );
		}
		check_admin_referer( $accion );
	}

	/* ---- Acciones (POST con nonce) ---- */

	public static function guardar() {
		self::permiso( 'gp_guardar' );
		$mail = isset( $_POST['gp_mail'] ) ? sanitize_email( wp_unslash( $_POST['gp_mail'] ) ) : '';
		update_option( GP_OPT_MAIL, $mail, false );
		$quiere_activo = isset( $_POST['gp_modo'] ) && 'activo' === $_POST['gp_modo'];
		if ( $quiere_activo && empty( $_POST['gp_confirmo'] ) ) {
			self::volver( array( 'gp_msg' => 'falta_confirmar' ) );
		}
		update_option( GP_OPT_MODO, $quiere_activo ? 'activo' : 'prueba' );
		self::volver( array( 'gp_msg' => 'guardado' ) );
	}

	public static function simular() {
		self::permiso( 'gp_simular' );
		GP_Pausa::correr( true ); // nunca cambia nada
		self::volver( array( 'gp_msg' => 'simulado' ) );
	}

	/** Paso 2 de la carga inicial: escribe SOLO las filas tildadas, con la fecha revisada, y nunca pisa una fecha ya cargada. */
	public static function cargar() {
		self::permiso( 'gp_cargar' );
		$sel   = isset( $_POST['sel'] ) && is_array( $_POST['sel'] ) ? array_map( 'absint', array_keys( wp_unslash( $_POST['sel'] ) ) ) : array();
		$fechas = isset( $_POST['fecha'] ) && is_array( $_POST['fecha'] ) ? wp_unslash( $_POST['fecha'] ) : array();
		$ok = 0;
		$salteadas = 0;
		foreach ( $sel as $id ) {
			$f = GP_Campo::normalizar( isset( $fechas[ $id ] ) ? sanitize_text_field( $fechas[ $id ] ) : '' );
			$p = wc_get_product( $id );
			if ( '' === $f || ! $p || '' !== (string) $p->get_meta( GP_META_FECHA ) ) {
				$salteadas++;
				continue;
			}
			$p->update_meta_data( GP_META_FECHA, $f );
			$p->save();
			GP_Pausa::registrar( gp_hoy(), array( 'id' => $id, 'nombre' => $p->get_name(), 'sku' => (string) $p->get_sku(), 'fin' => $f ), 'carga_inicial', 'Fecha cargada tras revisión.' );
			$ok++;
		}
		self::volver( array( 'gp_msg' => 'cargado', 'gp_ok' => $ok, 'gp_salt' => $salteadas ) );
	}

	/* ---- Pantalla ---- */

	public static function pagina() {
		if ( ! current_user_can( self::CAP ) ) {
			return;
		}
		$modo = GP_Pausa::modo();
		echo '<div class="wrap"><h1>Preventas</h1>';
		self::avisos();
		self::bloque_estado( $modo );
		self::bloque_simulacion();
		self::bloque_carga();
		self::bloque_registro();
		echo '</div>';
	}

	private static function avisos() {
		$m = isset( $_GET['gp_msg'] ) ? sanitize_key( wp_unslash( $_GET['gp_msg'] ) ) : ''; // phpcs:ignore WordPress.Security.NonceVerification.Recommended
		$t = array(
			'guardado'       => array( 'updated', 'Configuración guardada.' ),
			'simulado'       => array( 'updated', 'Simulación hecha: no se cambió nada.' ),
			'falta_confirmar' => array( 'error', 'Para activar el pausado automático tenés que tildar la confirmación. Sigue en modo prueba.' ),
		);
		if ( isset( $t[ $m ] ) ) {
			echo '<div class="notice notice-' . ( 'updated' === $t[ $m ][0] ? 'success' : 'error' ) . '"><p>' . esc_html( $t[ $m ][1] ) . '</p></div>';
		}
		if ( 'cargado' === $m ) {
			$ok = isset( $_GET['gp_ok'] ) ? absint( $_GET['gp_ok'] ) : 0; // phpcs:ignore WordPress.Security.NonceVerification.Recommended
			$sa = isset( $_GET['gp_salt'] ) ? absint( $_GET['gp_salt'] ) : 0; // phpcs:ignore WordPress.Security.NonceVerification.Recommended
			echo '<div class="notice notice-success"><p>Fechas cargadas: ' . (int) $ok . '. Saltadas (fecha vacía/inválida o producto que ya tenía fecha): ' . (int) $sa . '.</p></div>';
		}
	}

	private static function bloque_estado( $modo ) {
		$prox = wp_next_scheduled( GP_HOOK_CRON );
		$cuando = $prox ? wp_date( 'd/m/Y H:i', $prox, new DateTimeZone( GP_TZ ) ) . ' (hora Argentina)' : 'NO programada (se reprograma sola al abrir el admin)';
		echo '<h2>Estado</h2>';
		echo '<p>Modo actual: <strong style="color:' . ( 'activo' === $modo ? '#b32d2e' : '#1d6f2b' ) . '">' . ( 'activo' === $modo ? 'ACTIVO (pausa de verdad)' : 'PRUEBA (no cambia nada)' ) . '</strong> · Próxima ejecución: ' . esc_html( $cuando ) . '</p>';
		echo '<form method="post" action="' . esc_url( admin_url( 'admin-post.php' ) ) . '">';
		wp_nonce_field( 'gp_guardar' );
		echo '<input type="hidden" name="action" value="gp_guardar">';
		echo '<table class="form-table"><tr><th>Modo</th><td><label><input type="radio" name="gp_modo" value="prueba" ' . checked( $modo, 'prueba', false ) . '> Prueba: la tarea solo calcula qué pausaría (no cambia productos ni manda mails)</label><br><label><input type="radio" name="gp_modo" value="activo" ' . checked( $modo, 'activo', false ) . '> Activo: pausa los vencidos y manda el mail</label><br><label><input type="checkbox" name="gp_confirmo" value="1"> Entiendo que en modo activo se pausan productos reales (solo hace falta tildarlo al activar).</label></td></tr>';
		echo '<tr><th>Mail del resumen</th><td><input type="email" name="gp_mail" class="regular-text" value="' . esc_attr( get_option( GP_OPT_MAIL, '' ) ) . '" placeholder="' . esc_attr( get_option( 'admin_email' ) ) . '"><p class="description">Si queda vacío se usa el mail del administrador del sitio. Se manda UN solo mail por día, y solo si se pausó algo.</p></td></tr></table>';
		submit_button( 'Guardar' );
		echo '</form>';
	}

	private static function bloque_simulacion() {
		echo '<h2>Qué pausaría hoy (simulación)</h2>';
		echo '<form method="post" action="' . esc_url( admin_url( 'admin-post.php' ) ) . '" style="margin-bottom:8px">';
		wp_nonce_field( 'gp_simular' );
		echo '<input type="hidden" name="action" value="gp_simular"><button class="button">Simular ahora</button> <span class="description">No cambia nada, en ningún modo.</span></form>';
		$s = get_option( GP_OPT_SIMULACION );
		if ( ! is_array( $s ) ) {
			echo '<p>Todavía no hay simulaciones.</p>';
			return;
		}
		echo '<p>Última simulación: ' . esc_html( $s['hora'] ) . ' (fecha de corte: productos con fin anterior a ' . esc_html( $s['hoy'] ) . ').</p>';
		if ( empty( $s['items'] ) ) {
			echo '<p><em>No habría pausado nada.</em></p>';
			return;
		}
		echo '<table class="widefat striped" style="max-width:900px"><thead><tr><th>Producto</th><th>SKU</th><th>Fin de preventa</th></tr></thead><tbody>';
		foreach ( $s['items'] as $f ) {
			echo '<tr><td><a href="' . esc_url( $f['editar'] ) . '">' . esc_html( $f['nombre'] ) . '</a></td><td>' . esc_html( $f['sku'] ) . '</td><td>' . esc_html( $f['fin'] ) . '</td></tr>';
		}
		echo '</tbody></table>';
	}

	private static function bloque_registro() {
		$reg = get_option( GP_OPT_REGISTRO, array() );
		echo '<h2>Registro</h2>';
		if ( ! $reg ) {
			echo '<p>Sin movimientos todavía.</p>';
			return;
		}
		echo '<table class="widefat striped" style="max-width:1000px"><thead><tr><th>Fecha</th><th>Producto</th><th>SKU</th><th>Fin de preventa</th><th>Movimiento</th><th>Nota</th></tr></thead><tbody>';
		foreach ( array_slice( $reg, 0, 200 ) as $r ) {
			echo '<tr><td>' . esc_html( $r['hora'] ) . '</td><td><a href="' . esc_url( get_edit_post_link( (int) $r['id'], 'raw' ) ) . '">' . esc_html( $r['nombre'] ) . '</a></td><td>' . esc_html( $r['sku'] ) . '</td><td>' . esc_html( $r['fin'] ) . '</td><td>' . esc_html( $r['tipo'] ) . '</td><td>' . esc_html( $r['nota'] ) . '</td></tr>';
		}
		echo '</tbody></table><p class="description">Se guardan los últimos ' . (int) GP_REGISTRO_MAX . ' movimientos (se muestran 200).</p>';
	}

	/* ---- Carga inicial ---- */

	private static function bloque_carga() {
		echo '<h2>Carga inicial de fechas (una sola vez)</h2>';
		echo '<p>Paso 1 es <strong>solo lectura</strong>: lee la descripción corta de los productos que dicen «preventa», interpreta la fecha y te muestra la tabla. Paso 2 (cargar) solo corre cuando vos tildás filas y aprobás. Si una fecha es ambigua o no se entiende, queda en blanco y marcada: no se inventa nada. Las fechas numéricas se leen como día/mes/año. <strong>Ojo:</strong> la fecha del texto puede ser la de llegada y no la de fin de preventa; por eso se muestra el texto.</p>';
		$leer = isset( $_GET['gp_leer'] ) && wp_verify_nonce( isset( $_GET['_wpnonce'] ) ? sanitize_text_field( wp_unslash( $_GET['_wpnonce'] ) ) : '', 'gp_leer' ); // phpcs:ignore
		if ( ! $leer ) {
			echo '<p><a class="button button-primary" href="' . esc_url( wp_nonce_url( add_query_arg( array( 'page' => 'gp-preventas', 'gp_leer' => 1 ), admin_url( 'admin.php' ) ), 'gp_leer' ) ) . '">Paso 1: leer descripciones (solo lectura)</a></p>';
			return;
		}
		$ids = get_posts( array(
			'post_type' => 'product', 'post_status' => array( 'publish', 'draft', 'pending', 'private' ), 'posts_per_page' => -1, 'fields' => 'ids', 'no_found_rows' => true,
			's' => '', 'orderby' => 'title', 'order' => 'ASC',
		) );
		$filas = array();
		foreach ( $ids as $id ) {
			$p = wc_get_product( $id );
			if ( ! $p ) {
				continue;
			}
			$corta = (string) $p->get_short_description();
			if ( ! preg_match( '/pre-?\s?venta/iu', $corta ) ) {
				continue;
			}
			$r = GP_Parser::interpretar( $corta );
			$filas[] = array( 'id' => $id, 'nombre' => $p->get_name(), 'sku' => (string) $p->get_sku(), 'r' => $r, 'ctx' => GP_Parser::contexto( $corta ), 'ya' => (string) $p->get_meta( GP_META_FECHA ) );
		}
		if ( ! $filas ) {
			echo '<p><em>No se encontró ningún producto con «preventa» en la descripción corta.</em></p>';
			return;
		}
		$etq = array( 'ok' => array( 'OK', '#1d6f2b' ), 'ambigua' => array( 'AMBIGUA · REVISAR', '#b26a00' ), 'no_se_entiende' => array( 'NO SE ENTIENDE · REVISAR', '#b32d2e' ), 'sin_fecha' => array( 'SIN FECHA', '#646970' ) );
		echo '<form method="post" action="' . esc_url( admin_url( 'admin-post.php' ) ) . '">';
		wp_nonce_field( 'gp_cargar' );
		echo '<input type="hidden" name="action" value="gp_cargar">';
		echo '<p>' . count( $filas ) . ' producto(s). Las filas OK vienen tildadas; podés corregir una fecha a mano o tildar otras después de revisarlas.</p>';
		echo '<table class="widefat striped"><thead><tr><th>Cargar</th><th>Producto</th><th>SKU</th><th>Texto encontrado</th><th>Fecha interpretada</th><th>Estado</th></tr></thead><tbody>';
		foreach ( $filas as $f ) {
			$e = $etq[ $f['r']['estado'] ];
			$ya = '' !== $f['ya'];
			echo '<tr><td><input type="checkbox" name="sel[' . (int) $f['id'] . ']" value="1" ' . ( 'ok' === $f['r']['estado'] && ! $ya ? 'checked' : '' ) . ( $ya ? ' disabled' : '' ) . '></td>';
			echo '<td><a href="' . esc_url( get_edit_post_link( $f['id'], 'raw' ) ) . '">' . esc_html( $f['nombre'] ) . '</a></td><td>' . esc_html( $f['sku'] ) . '</td>';
			echo '<td><strong>' . esc_html( $f['r']['texto'] ) . '</strong><br><small style="color:#646970">' . esc_html( $f['ctx'] ) . '</small></td>';
			echo '<td>' . ( $ya ? esc_html( $f['ya'] ) . ' <em>(ya cargada, no se toca)</em>' : '<input type="text" name="fecha[' . (int) $f['id'] . ']" value="' . esc_attr( $f['r']['fecha'] ) . '" placeholder="AAAA-MM-DD" size="11">' ) . '</td>';
			echo '<td><span style="color:' . esc_attr( $e[1] ) . ';font-weight:600">' . esc_html( $e[0] ) . '</span><br><small>' . esc_html( $f['r']['nota'] ) . '</small></td></tr>';
		}
		echo '</tbody></table>';
		submit_button( 'Paso 2: aprobar y cargar las fechas tildadas', 'primary', 'submit', true, array( 'onclick' => "return confirm('Se van a escribir las fechas tildadas en el campo nuevo. ¿Seguro?');" ) );
		echo '</form>';
	}
}
