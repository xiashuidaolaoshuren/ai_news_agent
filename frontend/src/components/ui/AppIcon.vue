<script setup lang="ts">
import {
  AlertTriangle,
  Archive,
  ArrowDown,
  ArrowUp,
  Ban,
  BookOpen,
  Check,
  ChevronRight,
  Clock,
  Copy,
  Dot,
  Download,
  ExternalLink,
  FlaskConical,
  History,
  Info,
  Layers,
  LoaderCircle,
  Lock,
  Mail,
  Menu,
  MessageSquare,
  Moon,
  Pencil,
  Phone,
  Plus,
  RefreshCw,
  Send,
  Settings,
  Reply,
  Search,
  Sparkles,
  Square,
  Sun,
  SquareTerminal,
  Trash,
  X,
} from 'lucide-vue-next'
import { computed } from 'vue'

const props = defineProps<{
  name:
    | 'alert'
    | 'ext'
    | 'reply'
    | 'layers'
    | 'spark'
    | 'plus'
    | 'search'
    | 'pencil'
    | 'trash'
    | 'check'
    | 'close'
    | 'menu'
    | 'history'
    | 'flask'
    | 'info'
    | 'load'
    | 'moon'
    | 'sun'
    | 'dot'
    | 'refresh'
    | 'ban'
    | 'up'
    | 'down'
    | 'stop'
    | 'gear'
    | 'lock'
    | 'book'
    | 'archive'
    | 'chev'
    | 'clock'
    | 'msg'
    | 'mail'
    | 'phone'
    | 'terminal'
    | 'copy'
    | 'download'
    | 'send'
  }>()

const ICONS = {
  alert: AlertTriangle,
  ext: ExternalLink,
  reply: Reply,
  layers: Layers,
  spark: Sparkles,
  plus: Plus,
  search: Search,
  pencil: Pencil,
  trash: Trash,
  check: Check,
  close: X,
  menu: Menu,
  history: History,
  flask: FlaskConical,
  info: Info,
  load: LoaderCircle,
  moon: Moon,
  sun: Sun,
  dot: Dot,
  refresh: RefreshCw,
  ban: Ban,
  up: ArrowUp,
  down: ArrowDown,
  stop: Square,
  gear: Settings,
  lock: Lock,
  book: BookOpen,
  archive: Archive,
  chev: ChevronRight,
  clock: Clock,
  msg: MessageSquare,
  mail: Mail,
  phone: Phone,
  terminal: SquareTerminal,
  copy: Copy,
  download: Download,
  send: Send,
} as const

const icon = computed(() => ICONS[props.name])
</script>

<template>
  <component :is="icon" class="ic" :size="16" :stroke-width="1.75" aria-hidden="true" />
</template>
