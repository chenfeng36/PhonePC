// Keys offered on the phone screen, named the way the PC's input module expects.
export const KEY_GROUPS = [
  { title: "常用", keys: [["esc", "Esc"], ["tab", "Tab"], ["alt+tab", "切换"], ["win", "Win"], ["enter", "回车"], ["backspace", "退格"], ["del", "删除"], ["ctrl+esc", "开始"]] },
  { title: "编辑", keys: [["ctrl+c", "复制"], ["ctrl+x", "剪切"], ["ctrl+v", "粘贴"], ["ctrl+z", "撤销"], ["ctrl+a", "全选"], ["ctrl+s", "保存"], ["ctrl+f", "查找"], ["ctrl+p", "打印"]] },
  { title: "窗口", keys: [["win+d", "桌面"], ["win+e", "文件"], ["win+l", "锁屏"], ["alt+f4", "关闭"], ["win+up", "最大化"], ["win+down", "还原"], ["win+left", "左半"], ["win+right", "右半"]] },
  { title: "移动", keys: [["up", "↑"], ["down", "↓"], ["left", "←"], ["right", "→"], ["home", "Home"], ["end", "End"], ["pgup", "PgUp"], ["pgdn", "PgDn"]] },
  { title: "功能键", keys: Array.from({ length: 12 }, (_, i) => [`f${i + 1}`, `F${i + 1}`]) },
];

export const MODIFIERS = [["ctrl", "Ctrl", "ControlLeft"], ["alt", "Alt", "AltLeft"], ["shift", "Shift", "ShiftLeft"]];

// Keys a physical keyboard attached to the phone can send; the names are KeyboardEvent.code values
// that the PC knows how to inject.
export const KNOWN_CODES = /^(Key[A-Z]|Digit\d|F\d{1,2}|Numpad\d|Numpad(Enter|Add|Subtract|Multiply|Decimal)|Arrow(Up|Down|Left|Right)|Control(Left|Right)|Alt(Left|Right)|Shift(Left|Right)|OS(Left|Right)|Escape|Backspace|Tab|Enter|Space|Minus|Equal|BracketLeft|BracketRight|Backslash|Semicolon|Quote|Backquote|Comma|Period|Slash|ContextMenu|CapsLock|NumLock|ScrollLock|PrintScreen|Pause|Insert|Delete|Home|End|PageUp|PageDown)$/;

// Chords that lock the PC: the lock screen cannot be captured or unlocked remotely, so ask first.
export const CONFIRM_FIRST = new Set(["win+l"]);
