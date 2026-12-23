<?php
/**
 * Lee una fecha desde un texto libre (descripción corta). Clase pura, sin WordPress: se prueba aparte.
 * Regla: nunca inventa. Si hay varias fechas distintas, falta el año o el día, o no existe en el calendario => en blanco y marcada.
 * Convención: las fechas numéricas son día/mes/año (formato argentino).
 */
if ( ! defined( 'ABSPATH' ) && ! defined( 'GP_TEST' ) ) {
	exit;
}

class GP_Parser {

	const MESES = array(
		'enero' => 1, 'febrero' => 2, 'marzo' => 3, 'abril' => 4, 'mayo' => 5, 'junio' => 6,
		'julio' => 7, 'agosto' => 8, 'septiembre' => 9, 'setiembre' => 9, 'octubre' => 10, 'noviembre' => 11, 'diciembre' => 12,
	);

	/**
	 * @return array{estado:string, fecha:string, texto:string, nota:string}
	 *   estado: ok | ambigua | no_se_entiende | sin_fecha
	 */
	public static function interpretar( $html ) {
		$t = self::limpiar( $html );
		if ( '' === $t ) {
			return self::res( 'sin_fecha', '', '', 'Descripción corta vacía.' );
		}
		$hallazgos = self::buscar( $t );
		if ( ! $hallazgos ) {
			return self::res( 'sin_fecha', '', '', 'No se encontró ninguna fecha.' );
		}
		$validas = array();
		$textos  = array();
		$invalida = null;
		$dudosa   = null;
		foreach ( $hallazgos as $h ) {
			$textos[] = $h['texto'];
			if ( 'valida' === $h['tipo'] ) {
				$validas[ $h['fecha'] ] = $h;
			} elseif ( 'invalida' === $h['tipo'] ) {
				$invalida = $h;
			} else {
				$dudosa = $h;
			}
		}
		$texto = implode( ' | ', array_unique( $textos ) );
		if ( count( $validas ) > 1 ) {
			return self::res( 'ambigua', '', $texto, 'Hay varias fechas distintas: no se sabe cuál es el fin de la preventa.' );
		}
		if ( count( $validas ) === 1 && ( $invalida || $dudosa ) ) {
			return self::res( 'ambigua', '', $texto, 'Hay una fecha completa y otra incompleta o inválida: revisar a mano.' );
		}
		if ( count( $validas ) === 1 ) {
			$h = reset( $validas );
			return self::res( 'ok', $h['fecha'], $texto, $h['nota'] );
		}
		if ( $dudosa ) {
			return self::res( 'ambigua', '', $texto, $dudosa['nota'] );
		}
		return self::res( 'no_se_entiende', '', $texto, $invalida['nota'] );
	}

	private static function res( $estado, $fecha, $texto, $nota ) {
		return array( 'estado' => $estado, 'fecha' => $fecha, 'texto' => $texto, 'nota' => $nota );
	}

	public static function limpiar( $html ) {
		$t = html_entity_decode( strip_tags( (string) $html ), ENT_QUOTES | ENT_HTML5, 'UTF-8' );
		$t = str_replace( "\xC2\xA0", ' ', $t );
		return trim( preg_replace( '/\s+/u', ' ', $t ) );
	}

	/** Todas las fechas / pseudo-fechas del texto, con su contexto. */
	private static function buscar( $t ) {
		$out  = array();
		$usado = array();
		$mark = function ( $ini, $len ) use ( &$usado ) {
			for ( $i = $ini; $i < $ini + $len; $i++ ) {
				$usado[ $i ] = true;
			}
		};
		$libre = function ( $ini, $len ) use ( &$usado ) {
			for ( $i = $ini; $i < $ini + $len; $i++ ) {
				if ( isset( $usado[ $i ] ) ) {
					return false;
				}
			}
			return true;
		};
		$meses = implode( '|', array_keys( self::MESES ) );

		// 1) AAAA-MM-DD
		if ( preg_match_all( '/(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)/u', $t, $m, PREG_SET_ORDER | PREG_OFFSET_CAPTURE ) ) {
			foreach ( $m as $x ) {
				$mark( $x[0][1], strlen( $x[0][0] ) );
				$out[] = self::armar( (int) $x[1][0], (int) $x[2][0], (int) $x[3][0], $x[0][0], 'Formato AAAA-MM-DD.' );
			}
		}
		// 2) «15 de marzo de 2026» / «15 marzo 2026» / «15 de marzo del 26»
		if ( preg_match_all( '/(?<!\d)(\d{1,2})\s*(?:º|°|ro|ero)?\s+(?:de\s+)?(' . $meses . ')\b(?:\s+(?:de(?:l)?\s+)?(\d{4}|\d{2})(?!\d))?/iu', $t, $m, PREG_SET_ORDER | PREG_OFFSET_CAPTURE ) ) {
			foreach ( $m as $x ) {
				if ( ! $libre( $x[0][1], strlen( $x[0][0] ) ) ) {
					continue;
				}
				$mark( $x[0][1], strlen( $x[0][0] ) );
				$mes = self::MESES[ self::minus( $x[2][0] ) ];
				if ( empty( $x[3][0] ) ) {
					$out[] = array( 'tipo' => 'dudosa', 'fecha' => '', 'texto' => $x[0][0], 'nota' => 'La fecha no trae año: no se completa sola.' );
				} else {
					$out[] = self::armar( self::anio( $x[3][0] ), $mes, (int) $x[1][0], $x[0][0], 'Fecha escrita con el mes en letras.' );
				}
			}
		}
		// 3) «marzo de 2026» (sin día)
		if ( preg_match_all( '/\b(' . $meses . ')\s+(?:de(?:l)?\s+)?(\d{4})(?!\d)/iu', $t, $m, PREG_SET_ORDER | PREG_OFFSET_CAPTURE ) ) {
			foreach ( $m as $x ) {
				if ( ! $libre( $x[0][1], strlen( $x[0][0] ) ) ) {
					continue;
				}
				$mark( $x[0][1], strlen( $x[0][0] ) );
				$out[] = array( 'tipo' => 'dudosa', 'fecha' => '', 'texto' => $x[0][0], 'nota' => 'Trae mes y año pero no el día.' );
			}
		}
		// 4) DD/MM/AAAA, DD-MM-AAAA, DD.MM.AAAA, DD/MM/AA y DD/MM (sin año)
		if ( preg_match_all( '/(?<![\d\/\-.])(\d{1,2})\s*[\/\-.]\s*(\d{1,2})(?:\s*[\/\-.]\s*(\d{4}|\d{2}))?(?![\d\/])/u', $t, $m, PREG_SET_ORDER | PREG_OFFSET_CAPTURE ) ) {
			foreach ( $m as $x ) {
				if ( ! $libre( $x[0][1], strlen( $x[0][0] ) ) ) {
					continue;
				}
				$mark( $x[0][1], strlen( $x[0][0] ) );
				if ( empty( $x[3][0] ) ) {
					$out[] = array( 'tipo' => 'dudosa', 'fecha' => '', 'texto' => $x[0][0], 'nota' => 'La fecha no trae año: no se completa sola.' );
					continue;
				}
				$out[] = self::armar( self::anio( $x[3][0] ), (int) $x[2][0], (int) $x[1][0], $x[0][0], 'Numérica día/mes/año (formato argentino).' );
			}
		}
		return $out;
	}

	private static function minus( $s ) {
		return function_exists( 'mb_strtolower' ) ? mb_strtolower( $s, 'UTF-8' ) : strtolower( $s );
	}

	private static function anio( $a ) {
		$a = (int) $a;
		return $a < 100 ? 2000 + $a : $a;
	}

	private static function armar( $y, $m, $d, $texto, $nota ) {
		if ( $y < 2000 || $y > 2100 || ! checkdate( $m, $d, $y ) ) {
			return array( 'tipo' => 'invalida', 'fecha' => '', 'texto' => $texto, 'nota' => 'La fecha no existe en el calendario o está fuera de rango.' );
		}
		return array( 'tipo' => 'valida', 'fecha' => sprintf( '%04d-%02d-%02d', $y, $m, $d ), 'texto' => $texto, 'nota' => $nota );
	}

	/** Recorte del texto alrededor del hallazgo, para que quien revisa vea el contexto (la fecha puede ser de llegada y no de fin). */
	public static function contexto( $html, $largo = 140 ) {
		$t = self::limpiar( $html );
		return function_exists( 'mb_strlen' ) && mb_strlen( $t, 'UTF-8' ) > $largo ? mb_substr( $t, 0, $largo, 'UTF-8' ) . '…' : $t;
	}
}
