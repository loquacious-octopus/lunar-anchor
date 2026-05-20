import _traverse from '@babel/traverse';

const traverse = _traverse.default || _traverse;

const CURVE_CTORS = new Set([
  'Curve',
  'CurvePath',
  'CatmullRomCurve3',
  'CubicBezierCurve3',
  'LineCurve3',
  'QuadraticBezierCurve3',
  'EllipseCurve',
  'ArcCurve',
  'LineCurve',
  'SplineCurve',
  'QuadraticBezierCurve',
  'CubicBezierCurve',
]);

const LOOP_TYPES = new Set([
  'ForStatement',
  'ForInStatement',
  'ForOfStatement',
  'WhileStatement',
  'DoWhileStatement',
]);

export function analyzeGeometryInventory(ast, requirements) {
  const features = Array.isArray(requirements?.features)
    ? requirements.features
    : [];
  if (features.length === 0) return [];

  const inventory = collectInventory(ast);
  const failures = [];
  for (const feature of features) {
    if (satisfiesFeature(feature, inventory)) continue;
    failures.push({
      stage: 'static_analysis',
      rule: 'GEOMETRY_INVENTORY_MISSING',
      detail: `${describeFeature(feature)}; observed ${formatInventory(inventory)}`,
    });
  }
  return failures;
}

function collectInventory(ast) {
  const inventory = {
    mesh: 0,
    meshInLoop: 0,
    instancedMesh: 0,
    textGeometry: 0,
    torus: 0,
    ring: 0,
    tubeGeometry: 0,
    curve: 0,
    shape: 0,
    extrude: 0,
    plane: 0,
    circle: 0,
  };

  traverse(ast, {
    NewExpression(path) {
      const ctor = threeCtorName(path.node.callee);
      if (!ctor) return;

      if (ctor === 'Mesh') {
        inventory.mesh += 1;
        if (hasLoopAncestor(path)) inventory.meshInLoop += 1;
      } else if (ctor === 'InstancedMesh') {
        inventory.instancedMesh += 1;
      } else if (ctor === 'TextGeometry') {
        inventory.textGeometry += 1;
      } else if (ctor === 'TorusGeometry' || ctor === 'TorusKnotGeometry') {
        inventory.torus += 1;
      } else if (ctor === 'RingGeometry') {
        inventory.ring += 1;
      } else if (ctor === 'TubeGeometry') {
        inventory.tubeGeometry += 1;
      } else if (CURVE_CTORS.has(ctor)) {
        inventory.curve += 1;
      } else if (ctor === 'Shape' || ctor === 'ShapeGeometry') {
        inventory.shape += 1;
      } else if (ctor === 'ExtrudeGeometry') {
        inventory.extrude += 1;
      } else if (ctor === 'PlaneGeometry') {
        inventory.plane += 1;
      } else if (ctor === 'CircleGeometry') {
        inventory.circle += 1;
      }
    },
  });

  return inventory;
}

function satisfiesFeature(feature, inventory) {
  const kind = feature?.kind;
  if (kind === 'repeated_element') {
    const minMeshes = Number.isFinite(feature.minMeshConstructors)
      ? Math.max(2, feature.minMeshConstructors)
      : 2;
    return (
      inventory.instancedMesh > 0 ||
      inventory.meshInLoop > 0 ||
      inventory.mesh >= minMeshes
    );
  }
  if (kind === 'curved_attachment') {
    return (
      inventory.curve > 0 ||
      inventory.tubeGeometry > 0 ||
      inventory.torus > 0 ||
      inventory.ring > 0
    );
  }
  if (kind === 'negative_space') {
    return (
      inventory.ring > 0 ||
      inventory.torus > 0 ||
      inventory.shape > 0 ||
      inventory.extrude > 0
    );
  }
  if (kind === 'ring_or_torus') {
    return inventory.ring > 0 || inventory.torus > 0;
  }
  if (kind === 'flat_label') {
    return (
      inventory.textGeometry > 0 ||
      inventory.plane > 0 ||
      inventory.circle > 0 ||
      inventory.shape > 0 ||
      inventory.extrude > 0
    );
  }
  return true;
}

function describeFeature(feature) {
  const label = String(feature?.label || feature?.kind || 'planned feature');
  const evidence = feature?.evidence ? ` from ${feature.evidence}` : '';
  if (feature?.kind === 'repeated_element') {
    return `planned repeated geometry "${label}"${evidence} needs InstancedMesh, looped Mesh creation, or at least ${feature.minMeshConstructors || 2} Mesh constructors`;
  }
  if (feature?.kind === 'curved_attachment') {
    return `planned curved/attached geometry "${label}"${evidence} needs TubeGeometry, a curve, TorusGeometry, or RingGeometry`;
  }
  if (feature?.kind === 'negative_space') {
    return `planned hole/opening geometry "${label}"${evidence} needs Ring/Torus/Shape/Extrude evidence`;
  }
  if (feature?.kind === 'ring_or_torus') {
    return `planned ring/tire geometry "${label}"${evidence} needs RingGeometry or TorusGeometry`;
  }
  if (feature?.kind === 'flat_label') {
    return `planned label/decal geometry "${label}"${evidence} needs flat/text geometry evidence`;
  }
  return `planned geometry "${label}"${evidence} is missing`;
}

function formatInventory(inventory) {
  const parts = [];
  for (const [key, value] of Object.entries(inventory)) {
    if (value > 0) parts.push(`${key}=${value}`);
  }
  return parts.length > 0 ? parts.join(', ') : 'no tracked geometry constructors';
}

function threeCtorName(callee) {
  if (
    callee?.type === 'MemberExpression' &&
    !callee.computed &&
    callee.object?.type === 'Identifier' &&
    callee.object.name === 'THREE' &&
    callee.property?.type === 'Identifier'
  ) {
    return callee.property.name;
  }
  return null;
}

function hasLoopAncestor(path) {
  let current = path.parentPath;
  while (current) {
    if (LOOP_TYPES.has(current.node?.type)) return true;
    current = current.parentPath;
  }
  return false;
}
