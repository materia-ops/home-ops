/**
 * Grafana plugin that gives the built-in themes Dark and Light the Materia
 * colours. Grafana loads it in the browser on every page.
 *
 * The values are copies from palette/palette.json in materia-ops/.github, under
 * the same names: first dark, then light. Only the dark amber of tile-warning
 * differs. Grafana writes dark text on a colour only when its brightness is
 * above 180: #EBAF37 has 179.3, #EBB137 has 180.4.
 *
 * Every other theme that a person can choose stays as it is. If this script
 * fails or does not load, Grafana keeps its own colours.
 */
define(['@grafana/data', '@grafana/runtime'], (data, { ThemeChangedEvent, config, getAppEvents }) => {
  const { createTheme, fieldColorModeRegistry } = data;
  const palette = {
    'accent-fill': ['#286CF4', '#2266ED'],
    'accent-fill-hover': ['#195DE4', '#0D53D9'],
    'accent-text': ['#B38FF6', '#773BC3'],
    'bg-hover': ['#1F2C39', '#EFF2F6'],
    'bg-overlay': ['#223040', '#FFFFFF'],
    'bg-page': ['#101820', '#F7F8FA'],
    'bg-raised': ['#18232E', '#FFFFFF'],
    'bg-selected': ['#30234E', '#E8E2FB'],
    'border-control': ['#697B8D', '#8290A3'],
    'border-line': ['#2A3745', '#D3D8DE'],
    'chart-1': ['#A085FB', '#8068DC'],
    'chart-2': ['#C98E53', '#8F5300'],
    'chart-3': ['#136ACC', '#0B4DA7'],
    'chart-4': ['#647303', '#8F9401'],
    'chart-5': ['#04B3B0', '#049FA6'],
    'chart-6': ['#A25280', '#8F185E'],
    'chart-other': ['#647280', '#818C9B'],
    'danger-bg': ['#4D121B', '#FFDDDD'],
    'danger-fill': ['#D73341', '#CE3538'],
    'danger-fill-hover': ['#C02435', '#B32228'],
    'danger-mark': ['#ED4851', '#C51A2B'],
    'danger-text': ['#F88280', '#B11D29'],
    focus: ['#CAB3F9', '#8B53DC'],
    'info-bg': ['#0F2931', '#DFF4FC'],
    'info-mark': ['#4CAAD3', '#096C91'],
    'info-text': ['#6EADCA', '#1B688A'],
    link: ['#7BA4FF', '#0F43D7'],
    'link-in-box-hover': ['#CCB5FC', '#582099'],
    'on-accent': ['#FFFFFF', '#FFFFFF'],
    'on-danger': ['#FFFFFF', '#FFFFFF'],
    'scale-4': ['#3D6BC2', '#6593EB'],
    'scale-5': ['#5889E6', '#3870DF'],
    'scale-6': ['#84AEFA', '#1A51BD'],
    'scale-7': ['#BED5FF', '#123780'],
    'split-1': ['#87BAFD', '#0B4196'],
    'split-2': ['#4885DF', '#3573DA'],
    'split-6': ['#B9742E', '#B96F28'],
    'split-7': ['#E8AE69', '#723E14'],
    'success-bg': ['#152B1F', '#E0F7E9'],
    'success-mark': ['#65D1A0', '#24986E'],
    'success-text': ['#65D1A0', '#00704E'],
    'syntax-variable': ['#4DBCC1', '#01727C'],
    'text-body': ['#BFC8D3', '#39414B'],
    'text-disabled': ['#535E69', '#9FA8B4'],
    'text-heading': ['#F1F4F8', '#0B0E14'],
    'text-muted': ['#8A99A8', '#5A6472'],
    'tile-warning': ['#EBB137', '#B6780B'],
    'warning-bg': ['#3B270C', '#FFECCA'],
    'warning-mark': ['#EBAF37', '#B6780B'],
    'warning-text': ['#EBAF37', '#865600'],
  };

  /**
   * The five shades of each hue, from super-light to dark: first for the dark
   * theme, then for the light one. Where the palette has no further colour that
   * can be told apart, two shades share one.
   */
  const hues = {
    red: [
      ['danger-text', 'danger-text', 'danger-mark', 'danger-fill', 'danger-fill'],
      ['danger-fill', 'danger-fill', 'danger-mark', 'danger-text', 'danger-text'],
    ],
    orange: [
      ['split-7', 'split-7', 'chart-2', 'split-6', 'split-6'],
      ['split-6', 'split-6', 'chart-2', 'split-7', 'split-7'],
    ],
    yellow: [
      ['tile-warning', 'tile-warning', 'tile-warning', 'tile-warning', 'tile-warning'],
      ['warning-mark', 'warning-mark', 'warning-mark', 'warning-text', 'warning-text'],
    ],
    green: [
      ['success-text', 'success-text', 'success-text', 'chart-5', 'chart-5'],
      ['success-mark', 'success-mark', 'success-text', 'syntax-variable', 'syntax-variable'],
    ],
    blue: [
      ['scale-7', 'scale-6', 'scale-5', 'scale-4', 'scale-4'],
      ['scale-4', 'scale-5', 'scale-6', 'scale-7', 'scale-7'],
    ],
    purple: [
      ['scale-7', 'focus', 'chart-1', 'chart-6', 'chart-6'],
      ['scale-4', 'chart-1', 'accent-text', 'link-in-box-hover', 'link-in-box-hover'],
    ],
  };
  const shades = ['super-light-', 'light-', '', 'semi-dark-', 'dark-'];

  /**
   * Six line colours, then grey for every further line. The mode "by series
   * name" filters this list and picks by a hash of the name. It gets the six
   * and four more instead of the greys, so that fewer lines share a colour.
   */
  const lineColours = (c) => {
    const six = [1, 2, 3, 4, 5, 6].map((n) => c(`chart-${n}`));
    const byName = [...six, ...[1, 2, 6, 7].map((n) => c(`split-${n}`))];
    const lines = [...six, ...Array(194).fill(c('chart-other'))];
    lines.filter = () => byName;
    return lines;
  };

  const materia = (name, mode, index) => {
    const c = (name) => palette[name][index];
    const state = (kind, text) => ({
      main: c(`${kind}-text`),
      shade: c(`${kind}-text`),
      text: c(`${kind}-text`),
      border: c(`${kind}-mark`),
      borderTransparent: c(`${kind}-mark`),
      contrastText: text,
      transparent: c(`${kind}-bg`),
    });
    const brand = `linear-gradient(${c('accent-text')}, ${c('accent-text')})`;
    return createTheme({
      name,
      colors: {
        mode,
        primary: {
          main: c('accent-fill'),
          shade: c('accent-fill-hover'),
          text: c('link'),
          border: c('focus'),
          contrastText: c('on-accent'),
          transparent: c('bg-selected'),
        },
        secondary: {
          main: c('bg-raised'),
          shade: c('bg-hover'),
          text: c('text-body'),
          border: c('border-control'),
          contrastText: c('text-heading'),
          transparent: c('bg-hover'),
        },
        info: state('info', c('bg-page')),
        success: state('success', c('bg-page')),
        warning: state('warning', c('bg-page')),
        error: {
          ...state('danger', c('on-danger')),
          main: c('danger-fill'),
          shade: c('danger-fill-hover'),
        },
        text: {
          primary: c('text-body'),
          secondary: c('text-muted'),
          disabled: c('text-muted'),
          link: c('link'),
          maxContrast: c('text-heading'),
        },
        background: {
          canvas: c('bg-page'),
          primary: c('bg-raised'),
          secondary: c('bg-hover'),
          elevated: c('bg-overlay'),
        },
        border: { weak: c('border-line'), medium: c('border-control'), strong: c('text-muted') },
        gradients: { brandHorizontal: brand, brandVertical: brand },
        action: {
          hover: c('bg-hover'),
          focus: c('bg-selected'),
          selected: c('bg-selected'),
          selectedBorder: c('accent-text'),
          disabledBackground: c('bg-hover'),
          disabledText: c('text-disabled'),
        },
      },
      visualization: {
        hues: Object.entries(hues).map(([name, names]) => ({
          name,
          shades: names[index].map((colour, i) => ({ name: shades[i] + name, color: c(colour) })),
        })),
        palette: lineColours(c),
      },
    });
  };

  /**
   * A panel keeps the colours of the theme that was there when its data came.
   * This gives the same data the new colours, without a new query.
   */
  const recolour = (object) => {
    if (object?.clearFieldConfigCache) {
      object.clearFieldConfigCache();
      object.forceRender();
    }
    object?.forEachChild?.(recolour);
  };

  /**
   * Grafana builds a gradient such as Green-Yellow-Red once and then keeps it.
   * Only the ones listed here follow the theme: clearing Viridis breaks it.
   */
  const renewGradients = (theme) => {
    for (const id of ['GrYlRd', 'RdYlGr', 'BlYlRd', 'YlRd', 'BlPu', 'YlBl', 'blues', 'reds', 'greens', 'purples']) {
      const mode = fieldColorModeRegistry?.getIfExists?.(`continuous-${id}`);
      if (mode) {
        mode.interpolator = undefined;
        mode.reversedMode = undefined;
        mode.getColors?.(theme);
      }
    }
  };

  const themes = { Dark: materia('Dark', 'dark', 0), Light: materia('Light', 'light', 1) };

  /**
   * Takes the theme that Grafana shows now. After a change that is the one in
   * the event: Grafana 13 fills in config.theme2 later, and with a copy.
   */
  const apply = (current) => {
    const theme = themes[current.name];
    if (theme && theme !== current) {
      const event = new ThemeChangedEvent(theme);
      renewGradients(theme);
      config.theme2 = theme;
      getAppEvents().publish(event);
      recolour(window.__grafanaSceneContext);
    }
  };

  getAppEvents().subscribe(ThemeChangedEvent, ({ payload }) => setTimeout(apply, 0, payload));
  apply(config.theme2);
  return {};
});
