import { NodeCircleProgram } from "sigma/rendering";

function shapeProgram(distance: string) {
  return class extends NodeCircleProgram {
    getDefinition() {
      const circle = super.getDefinition();
      return {
        ...circle,
        FRAGMENT_SHADER_SOURCE: `
          precision highp float;
          varying vec4 v_color;
          varying vec2 v_diffVector;
          varying float v_radius;
          uniform float u_correctionRatio;

          void main() {
            vec2 p = v_diffVector / v_radius;
            float d = ${distance};
            #ifdef PICKING_MODE
              if (d > 0.0) discard;
              gl_FragColor = v_color;
            #else
              float halfEdge = 0.75 * u_correctionRatio;
              float coverage = 1.0 - smoothstep(-halfEdge, halfEdge, d * v_radius);
              float alpha = v_color.a * coverage;
              // Sigma's blend mode expects premultiplied color.
              gl_FragColor = vec4(v_color.rgb * alpha, alpha);
            #endif
          }
        `,
      };
    }
  };
}

export const NODE_SHAPES = {
  author: NodeCircleProgram,
  pub: shapeProgram("max(-p.y - 0.55, 0.866 * abs(p.x) + 0.5 * p.y - 0.55)"),
  repo: shapeProgram("max(abs(p.x), abs(p.y)) - 0.72"),
};
