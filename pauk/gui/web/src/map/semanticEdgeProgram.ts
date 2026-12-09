import { EdgeProgram } from "sigma/rendering";
import type { ProgramInfo } from "sigma/rendering";
import { floatColor } from "sigma/utils";
import type { EdgeDisplayData, NodeDisplayData, RenderParams } from "sigma/types";

const UNIFORMS = [
  "u_matrix",
  "u_sizeRatio",
  "u_correctionRatio",
  "u_pixelRatio",
  "u_feather",
  "u_minEdgeThickness",
  "u_viewport",
] as const;

const VERTEX = `
attribute vec2 a_positionStart;
attribute vec2 a_positionEnd;
attribute vec2 a_normal;
attribute vec4 a_color;
attribute vec4 a_id;
attribute float a_positionCoef;
attribute float a_normalCoef;
uniform mat3 u_matrix;
uniform float u_sizeRatio;
uniform float u_correctionRatio;
uniform vec2 u_viewport;
uniform float u_minEdgeThickness;
varying vec4 v_color;
varying float v_along;
varying float v_normal;
varying float v_thickness;
void main() {
  float normalLength = length(a_normal);
  vec2 unitNormal = a_normal / max(normalLength, 0.000001);
  float thickness = max(normalLength / u_sizeRatio, u_minEdgeThickness);
  #ifdef PICKING_MODE
  thickness = max(thickness, 4.0);
  #endif
  vec2 position = mix(a_positionStart, a_positionEnd, a_positionCoef);
  vec2 delta = unitNormal * a_normalCoef * thickness * u_correctionRatio;
  gl_Position = vec4((u_matrix * vec3(position + delta, 1.0)).xy, 0.0, 1.0);
  vec2 start = (u_matrix * vec3(a_positionStart, 1.0)).xy;
  vec2 end = (u_matrix * vec3(a_positionEnd, 1.0)).xy;
  v_along = a_positionCoef * length((end - start) * u_viewport * 0.5);
  v_normal = a_normalCoef;
  v_thickness = thickness;
  #ifdef PICKING_MODE
  v_color = a_id;
  #else
  v_color = a_color;
  #endif
  v_color.a *= 255.0 / 254.0;
}`;

const FRAGMENT = `
precision highp float;
uniform float u_pixelRatio;
uniform float u_feather;
varying vec4 v_color;
varying float v_along;
varying float v_normal;
varying float v_thickness;
void main() {
  #ifdef PICKING_MODE
  gl_FragColor = v_color;
  #else
  #ifdef DASHED
  if (mod(v_along, 10.0) > 6.0) discard;
  #endif
  float feather = max(u_feather / u_pixelRatio, 0.0001);
  float alpha = 1.0 - smoothstep(max(0.0, v_thickness - feather), v_thickness,
                               abs(v_normal) * v_thickness);
  gl_FragColor = v_color * alpha;
  #endif
}`;

/** A wider picking pass keeps thin repository edges usable without changing their appearance. */
export class RepositoryEdgeProgram extends EdgeProgram<(typeof UNIFORMS)[number]> {
  getDefinition() {
    const { FLOAT, UNSIGNED_BYTE, TRIANGLES } = WebGLRenderingContext;
    return {
      VERTICES: 6,
      VERTEX_SHADER_SOURCE: VERTEX,
      FRAGMENT_SHADER_SOURCE: FRAGMENT,
      METHOD: TRIANGLES,
      UNIFORMS,
      ATTRIBUTES: [
        { name: "a_positionStart", size: 2, type: FLOAT },
        { name: "a_positionEnd", size: 2, type: FLOAT },
        { name: "a_normal", size: 2, type: FLOAT },
        { name: "a_color", size: 4, type: UNSIGNED_BYTE, normalized: true },
        { name: "a_id", size: 4, type: UNSIGNED_BYTE, normalized: true },
      ],
      CONSTANT_ATTRIBUTES: [
        { name: "a_positionCoef", size: 1, type: FLOAT },
        { name: "a_normalCoef", size: 1, type: FLOAT },
      ],
      CONSTANT_DATA: [
        [0, 1],
        [0, -1],
        [1, 1],
        [1, 1],
        [0, -1],
        [1, -1],
      ],
    };
  }

  processVisibleItem(
    edgeIndex: number,
    startIndex: number,
    source: NodeDisplayData,
    target: NodeDisplayData,
    data: EdgeDisplayData,
  ): void {
    const dx = target.x - source.x,
      dy = target.y - source.y;
    const factor = (data.size || 1) / (Math.hypot(dx, dy) || 1);
    this.array.set(
      [
        source.x,
        source.y,
        target.x,
        target.y,
        -dy * factor,
        dx * factor,
        floatColor(data.color),
        edgeIndex,
      ],
      startIndex,
    );
  }

  setUniforms(params: RenderParams, { gl, uniformLocations: u }: ProgramInfo): void {
    gl.uniformMatrix3fv(u.u_matrix ?? null, false, params.matrix);
    gl.uniform1f(u.u_sizeRatio ?? null, params.sizeRatio);
    gl.uniform1f(u.u_correctionRatio ?? null, params.correctionRatio);
    gl.uniform1f(u.u_pixelRatio ?? null, params.pixelRatio);
    gl.uniform1f(u.u_feather ?? null, params.antiAliasingFeather);
    gl.uniform1f(u.u_minEdgeThickness ?? null, params.minEdgeThickness);
    gl.uniform2f(u.u_viewport ?? null, params.width, params.height);
  }
}

/** Screen-space dashes; the picking pass keeps the gaps clickable. */
export class SemanticEdgeProgram extends RepositoryEdgeProgram {
  getDefinition() {
    const definition = super.getDefinition();
    return {
      ...definition,
      FRAGMENT_SHADER_SOURCE: `#define DASHED\n${definition.FRAGMENT_SHADER_SOURCE}`,
    };
  }
}
