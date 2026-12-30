/**
 * Icon registry and helpers.
 *
 * Categories:
 * - `Icons`: general UI/brand glyphs.
 * - `UDFIcons`: action icons keyed by registry action (trigger/core/tools/ai).
 * - `providerIcons`: provider badges.
 * - `secretIcons`: credential type badges.
 *
 * Adding/reusing icons:
 * - Prefer reusing existing vendor icon components across categories.
 * - For `UDFIcons`, register entries via `createIconRenderer` for consistent
 *   wrapper/size handling; use `wrapperClassName`/`iconClassName` for tweaks.
 * - Use a custom renderer only when an icon needs overlays or extra layout.
 */
import type { LucideIcon } from "lucide-react"
import {
  Biohazard,
  Blend,
  BlocksIcon,
  Boxes,
  BoxIcon,
  BriefcaseBusiness,
  Bug,
  Building2Icon,
  CirclePlay,
  CircleStop,
  Code,
  Cpu,
  Crosshair,
  DatabaseIcon,
  FileKey,
  Fingerprint,
  Fish,
  FishSymbol,
  FolderTree,
  Gauge,
  Globe,
  GlobeLock,
  Headset,
  IterationCw,
  KeyRound,
  Landmark,
  Laptop,
  Link,
  ListChecks,
  LogInIcon,
  MailSearch,
  MapPin,
  MergeIcon,
  MessageCircleMore,
  MessageCirclePlus,
  MessageCircleX,
  Microscope,
  MonitorX,
  MousePointerClick,
  Network,
  Newspaper,
  Plug2,
  Repeat,
  ScanSearch,
  Search,
  SendIcon,
  Server,
  ShieldAlert,
  ShieldBan,
  ShieldPlus,
  Sparkles,
  SplitIcon,
  SquarePen,
  SquareTerminal,
  Swords,
  Table,
  Telescope,
  Timer,
  UserSearch,
  Users,
  Waypoints,
  WorkflowIcon,
  ZapIcon,
} from "lucide-react"

import { mcpCatalogProviderIcons } from "@/components/mcp-catalog-icons"
import { cn } from "@/lib/utils"

type IconProps = React.HTMLAttributes<SVGElement>
type CustomIconProps = IconProps & {
  flairsize?: "sm" | "md" | "lg"
  iconClassName?: string
}

export const Icons = {
  logo: (props: IconProps) => (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 27" {...props}>
      <path
        fill="currentColor"
        d="M12.3822 3.53999C12.054 4.02329 11.7313 4.53498 11.5029 4.91328L11.1972 5.41953L10.6118 5.50502C6.02493 6.17496 2.50435 10.1209 2.50435 14.8838C2.50435 20.1177 6.75443 24.363 12 24.363C17.2456 24.363 21.4957 20.1177 21.4957 14.8838C21.4957 13.5676 21.2276 12.317 20.7443 11.1811L23.0489 10.2015C23.6616 11.6415 24 13.2248 24 14.8838C24 21.5026 18.6262 26.866 12 26.866C5.37385 26.866 0 21.5026 0 14.8838C0 9.06384 4.15393 4.21622 9.66122 3.12927C9.96291 2.64898 10.3338 2.08367 10.689 1.59239C10.9283 1.26149 11.1866 0.927598 11.4273 0.67256C11.5426 0.550492 11.6976 0.399017 11.8781 0.276051C11.9682 0.214659 12.1098 0.128874 12.292 0.0696269C12.4715 0.0112944 12.7876 -0.0518963 13.1495 0.0685454C13.6061 0.220489 13.8519 0.558613 13.9453 0.69853C14.061 0.872024 14.1436 1.05531 14.2004 1.19425C14.2891 1.41119 14.3768 1.67991 14.4485 1.89969C14.4664 1.95427 14.4832 2.00584 14.4988 2.05285C14.5614 2.24116 14.6139 2.38741 14.6599 2.49826C15.5671 2.71414 16.9787 3.09593 17.9405 3.35607C17.9842 3.36788 18.0269 3.37943 18.0686 3.39071C18.3616 3.18553 18.7003 2.96937 19.0405 2.79063C19.3212 2.64317 19.6625 2.48908 20.0139 2.40633C20.3048 2.33782 20.9445 2.23484 21.5187 2.64313L21.9696 2.96371L22.036 3.51276C22.3815 6.36928 21.5919 9.66699 19.9031 11.8337C19.0456 12.9339 17.8926 13.8186 16.4631 14.1044C15.0114 14.3947 13.4757 14.0273 11.9567 13.0019L13.3583 10.9276C14.4482 11.6633 15.3117 11.782 15.9718 11.65C16.6542 11.5136 17.3256 11.0676 17.9275 10.2955C18.8835 9.0689 19.5007 7.21641 19.5982 5.37671C19.4144 5.50192 19.2444 5.62833 19.1112 5.7347L18.6176 6.1289L18.0072 5.96636C17.8011 5.91149 17.5325 5.83889 17.2281 5.75659C16.1191 5.45678 14.5341 5.02828 13.7587 4.85956C13.3554 4.77179 13.0724 4.54607 12.8974 4.36146C12.723 4.17742 12.5993 3.97563 12.5127 3.81222C12.466 3.72423 12.4226 3.63249 12.3822 3.53999ZM20.5964 4.84095C20.5964 4.84098 20.5952 4.84122 20.593 4.84157C20.5953 4.84109 20.5964 4.84092 20.5964 4.84095Z"
      />
    </svg>
  ),
  twitter: (props: IconProps) => (
    <svg
      {...props}
      height="23"
      viewBox="0 0 1200 1227"
      width="23"
      xmlns="http://www.w3.org/2000/svg"
    >
      <path d="M714.163 519.284L1160.89 0H1055.03L667.137 450.887L357.328 0H0L468.492 681.821L0 1226.37H105.866L515.491 750.218L842.672 1226.37H1200L714.137 519.284H714.163ZM569.165 687.828L521.697 619.934L144.011 79.6944H306.615L611.412 515.685L658.88 583.579L1055.08 1150.3H892.476L569.165 687.854V687.828Z" />
    </svg>
  ),
  gitHub: (props: IconProps) => (
    <svg viewBox="0 0 438.549 438.549" {...props}>
      <path
        fill="currentColor"
        d="M409.132 114.573c-19.608-33.596-46.205-60.194-79.798-79.8-33.598-19.607-70.277-29.408-110.063-29.408-39.781 0-76.472 9.804-110.063 29.408-33.596 19.605-60.192 46.204-79.8 79.8C9.803 148.168 0 184.854 0 224.63c0 47.78 13.94 90.745 41.827 128.906 27.884 38.164 63.906 64.572 108.063 79.227 5.14.954 8.945.283 11.419-1.996 2.475-2.282 3.711-5.14 3.711-8.562 0-.571-.049-5.708-.144-15.417a2549.81 2549.81 0 01-.144-25.406l-6.567 1.136c-4.187.767-9.469 1.092-15.846 1-6.374-.089-12.991-.757-19.842-1.999-6.854-1.231-13.229-4.086-19.13-8.559-5.898-4.473-10.085-10.328-12.56-17.556l-2.855-6.57c-1.903-4.374-4.899-9.233-8.992-14.559-4.093-5.331-8.232-8.945-12.419-10.848l-1.999-1.431c-1.332-.951-2.568-2.098-3.711-3.429-1.142-1.331-1.997-2.663-2.568-3.997-.572-1.335-.098-2.43 1.427-3.289 1.525-.859 4.281-1.276 8.28-1.276l5.708.853c3.807.763 8.516 3.042 14.133 6.851 5.614 3.806 10.229 8.754 13.846 14.842 4.38 7.806 9.657 13.754 15.846 17.847 6.184 4.093 12.419 6.136 18.699 6.136 6.28 0 11.704-.476 16.274-1.423 4.565-.952 8.848-2.383 12.847-4.285 1.713-12.758 6.377-22.559 13.988-29.41-10.848-1.14-20.601-2.857-29.264-5.14-8.658-2.286-17.605-5.996-26.835-11.14-9.235-5.137-16.896-11.516-22.985-19.126-6.09-7.614-11.088-17.61-14.987-29.979-3.901-12.374-5.852-26.648-5.852-42.826 0-23.035 7.52-42.637 22.557-58.817-7.044-17.318-6.379-36.732 1.997-58.24 5.52-1.715 13.706-.428 24.554 3.853 10.85 4.283 18.794 7.952 23.84 10.994 5.046 3.041 9.089 5.618 12.135 7.708 17.705-4.947 35.976-7.421 54.818-7.421s37.117 2.474 54.823 7.421l10.849-6.849c7.419-4.57 16.18-8.758 26.262-12.565 10.088-3.805 17.802-4.853 23.134-3.138 8.562 21.509 9.325 40.922 2.279 58.24 15.036 16.18 22.559 35.787 22.559 58.817 0 16.178-1.958 30.497-5.853 42.966-3.9 12.471-8.941 22.457-15.125 29.979-6.191 7.521-13.901 13.85-23.131 18.986-9.232 5.14-18.182 8.85-26.84 11.136-8.662 2.286-18.415 4.004-29.263 5.146 9.894 8.562 14.842 22.077 14.842 40.539v60.237c0 3.422 1.19 6.279 3.572 8.562 2.379 2.279 6.136 2.95 11.276 1.995 44.163-14.653 80.185-41.062 108.068-79.226 27.88-38.161 41.825-81.126 41.825-128.906-.01-39.771-9.818-76.454-29.414-110.049z"
      ></path>
    </svg>
  ),
  microsoft: (props: IconProps) => (
    <svg viewBox="0 0 88 88" {...props}>
      <path fill="#f25022" d="M0 0h41.39v41.39H0z"></path>
      <path fill="#00a4ef" d="M46.61 0H88v41.39H46.61z"></path>
      <path fill="#7fba00" d="M0 46.61h41.39V88H0z"></path>
      <path fill="#ffb900" d="M46.61 46.61H88V88H46.61z"></path>
    </svg>
  ),
  radix: (props: IconProps) => (
    <svg viewBox="0 0 25 25" fill="none" {...props}>
      <path
        d="M12 25C7.58173 25 4 21.4183 4 17C4 12.5817 7.58173 9 12 9V25Z"
        fill="currentcolor"
      ></path>
      <path d="M12 0H4V8H12V0Z" fill="currentcolor"></path>
      <path
        d="M17 8C19.2091 8 21 6.20914 21 4C21 1.79086 19.2091 0 17 0C14.7909 0 13 1.79086 13 4C13 6.20914 14.7909 8 17 8Z"
        fill="currentcolor"
      ></path>
    </svg>
  ),
  aria: (props: IconProps) => (
    <svg role="img" viewBox="0 0 24 24" fill="currentColor" {...props}>
      <path d="M13.966 22.624l-1.69-4.281H8.122l3.892-9.144 5.662 13.425zM8.884 1.376H0v21.248zm15.116 0h-8.884L24 22.624Z" />
    </svg>
  ),
  npm: (props: IconProps) => (
    <svg viewBox="0 0 24 24" {...props}>
      <path
        d="M1.763 0C.786 0 0 .786 0 1.763v20.474C0 23.214.786 24 1.763 24h20.474c.977 0 1.763-.786 1.763-1.763V1.763C24 .786 23.214 0 22.237 0zM5.13 5.323l13.837.019-.009 13.836h-3.464l.01-10.382h-3.456L12.04 19.17H5.113z"
        fill="currentColor"
      />
    </svg>
  ),
  yarn: (props: IconProps) => (
    <svg viewBox="0 0 24 24" {...props}>
      <path
        d="M12 0C5.375 0 0 5.375 0 12s5.375 12 12 12 12-5.375 12-12S18.625 0 12 0zm.768 4.105c.183 0 .363.053.525.157.125.083.287.185.755 1.154.31-.088.468-.042.551-.019.204.056.366.19.463.375.477.917.542 2.553.334 3.605-.241 1.232-.755 2.029-1.131 2.576.324.329.778.899 1.117 1.825.278.774.31 1.478.273 2.015a5.51 5.51 0 0 0 .602-.329c.593-.366 1.487-.917 2.553-.931.714-.009 1.269.445 1.353 1.103a1.23 1.23 0 0 1-.945 1.362c-.649.158-.95.278-1.821.843-1.232.797-2.539 1.242-3.012 1.39a1.686 1.686 0 0 1-.704.343c-.737.181-3.266.315-3.466.315h-.046c-.783 0-1.214-.241-1.45-.491-.658.329-1.51.19-2.122-.134a1.078 1.078 0 0 1-.58-1.153 1.243 1.243 0 0 1-.153-.195c-.162-.25-.528-.936-.454-1.946.056-.723.556-1.367.88-1.71a5.522 5.522 0 0 1 .408-2.256c.306-.727.885-1.348 1.32-1.737-.32-.537-.644-1.367-.329-2.21.227-.602.412-.936.82-1.08h-.005c.199-.074.389-.153.486-.259a3.418 3.418 0 0 1 2.298-1.103c.037-.093.079-.185.125-.283.31-.658.639-1.029 1.024-1.168a.94.94 0 0 1 .328-.06zm.006.7c-.507.016-1.001 1.519-1.001 1.519s-1.27-.204-2.266.871c-.199.218-.468.334-.746.44-.079.028-.176.023-.417.672-.371.991.625 2.094.625 2.094s-1.186.839-1.626 1.881c-.486 1.144-.338 2.261-.338 2.261s-.843.732-.899 1.487c-.051.663.139 1.2.343 1.515.227.343.51.176.51.176s-.561.653-.037.931c.477.25 1.283.394 1.71-.037.31-.31.371-1.001.486-1.283.028-.065.12.111.209.199.097.093.264.195.264.195s-.755.324-.445 1.066c.102.246.468.403 1.066.398.222-.005 2.664-.139 3.313-.296.375-.088.505-.283.505-.283s1.566-.431 2.998-1.357c.917-.598 1.293-.76 2.034-.936.612-.148.57-1.098-.241-1.084-.839.009-1.575.44-2.196.825-1.163.718-1.742.672-1.742.672l-.018-.032c-.079-.13.371-1.293-.134-2.678-.547-1.515-1.413-1.881-1.344-1.997.297-.5 1.038-1.297 1.334-2.78.176-.899.13-2.377-.269-3.151-.074-.144-.732.241-.732.241s-.616-1.371-.788-1.483a.271.271 0 0 0-.157-.046z"
        fill="currentColor"
      />
    </svg>
  ),
  pnpm: (props: IconProps) => (
    <svg viewBox="0 0 24 24" {...props}>
      <path
        d="M0 0v7.5h7.5V0zm8.25 0v7.5h7.498V0zm8.25 0v7.5H24V0zM8.25 8.25v7.5h7.498v-7.5zm8.25 0v7.5H24v-7.5zM0 16.5V24h7.5v-7.5zm8.25 0V24h7.498v-7.5zm8.25 0V24H24v-7.5z"
        fill="currentColor"
      />
    </svg>
  ),
  react: (props: IconProps) => (
    <svg viewBox="0 0 24 24" {...props}>
      <path
        d="M14.23 12.004a2.236 2.236 0 0 1-2.235 2.236 2.236 2.236 0 0 1-2.236-2.236 2.236 2.236 0 0 1 2.235-2.236 2.236 2.236 0 0 1 2.236 2.236zm2.648-10.69c-1.346 0-3.107.96-4.888 2.622-1.78-1.653-3.542-2.602-4.887-2.602-.41 0-.783.093-1.106.278-1.375.793-1.683 3.264-.973 6.365C1.98 8.917 0 10.42 0 12.004c0 1.59 1.99 3.097 5.043 4.03-.704 3.113-.39 5.588.988 6.38.32.187.69.275 1.102.275 1.345 0 3.107-.96 4.888-2.624 1.78 1.654 3.542 2.603 4.887 2.603.41 0 .783-.09 1.106-.275 1.374-.792 1.683-3.263.973-6.365C22.02 15.096 24 13.59 24 12.004c0-1.59-1.99-3.097-5.043-4.032.704-3.11.39-5.587-.988-6.38-.318-.184-.688-.277-1.092-.278zm-.005 1.09v.006c.225 0 .406.044.558.127.666.382.955 1.835.73 3.704-.054.46-.142.945-.25 1.44-.96-.236-2.006-.417-3.107-.534-.66-.905-1.345-1.727-2.035-2.447 1.592-1.48 3.087-2.292 4.105-2.295zm-9.77.02c1.012 0 2.514.808 4.11 2.28-.686.72-1.37 1.537-2.02 2.442-1.107.117-2.154.298-3.113.538-.112-.49-.195-.964-.254-1.42-.23-1.868.054-3.32.714-3.707.19-.09.4-.127.563-.132zm4.882 3.05c.455.468.91.992 1.36 1.564-.44-.02-.89-.034-1.345-.034-.46 0-.915.01-1.36.034.44-.572.895-1.096 1.345-1.565zM12 8.1c.74 0 1.477.034 2.202.093.406.582.802 1.203 1.183 1.86.372.64.71 1.29 1.018 1.946-.308.655-.646 1.31-1.013 1.95-.38.66-.773 1.288-1.18 1.87-.728.063-1.466.098-2.21.098-.74 0-1.477-.035-2.202-.093-.406-.582-.802-1.204-1.183-1.86-.372-.64-.71-1.29-1.018-1.946.303-.657.646-1.313 1.013-1.954.38-.66.773-1.286 1.18-1.868.728-.064 1.466-.098 2.21-.098zm-3.635.254c-.24.377-.48.763-.704 1.16-.225.39-.435.782-.635 1.174-.265-.656-.49-1.31-.676-1.947.64-.15 1.315-.283 2.015-.386zm7.26 0c.695.103 1.365.23 2.006.387-.18.632-.405 1.282-.66 1.933-.2-.39-.41-.783-.64-1.174-.225-.392-.465-.774-.705-1.146zm3.063.675c.484.15.944.317 1.375.498 1.732.74 2.852 1.708 2.852 2.476-.005.768-1.125 1.74-2.857 2.475-.42.18-.88.342-1.355.493-.28-.958-.646-1.956-1.1-2.98.45-1.017.81-2.01 1.085-2.964zm-13.395.004c.278.96.645 1.957 1.1 2.98-.45 1.017-.812 2.01-1.086 2.964-.484-.15-.944-.318-1.37-.5-1.732-.737-2.852-1.706-2.852-2.474 0-.768 1.12-1.742 2.852-2.476.42-.18.88-.342 1.356-.494zm11.678 4.28c.265.657.49 1.312.676 1.948-.64.157-1.316.29-2.016.39.24-.375.48-.762.705-1.158.225-.39.435-.788.636-1.18zm-9.945.02c.2.392.41.783.64 1.175.23.39.465.772.705 1.143-.695-.102-1.365-.23-2.006-.386.18-.63.406-1.282.66-1.933zM17.92 16.32c.112.493.2.968.254 1.423.23 1.868-.054 3.32-.714 3.708-.147.09-.338.128-.563.128-1.012 0-2.514-.807-4.11-2.28.686-.72 1.37-1.536 2.02-2.44 1.107-.118 2.154-.3 3.113-.54zm-11.83.01c.96.234 2.006.415 3.107.532.66.905 1.345 1.727 2.035 2.446-1.595 1.483-3.092 2.295-4.11 2.295-.22-.005-.406-.05-.553-.132-.666-.38-.955-1.834-.73-3.703.054-.46.142-.944.25-1.438zm4.56.64c.44.02.89.034 1.345.034.46 0 .915-.01 1.36-.034-.44.572-.895 1.095-1.345 1.565-.455-.47-.91-.993-1.36-1.565z"
        fill="currentColor"
      />
    </svg>
  ),
  tailwind: (props: IconProps) => (
    <svg viewBox="0 0 24 24" {...props}>
      <path
        d="M12.001,4.8c-3.2,0-5.2,1.6-6,4.8c1.2-1.6,2.6-2.2,4.2-1.8c0.913,0.228,1.565,0.89,2.288,1.624 C13.666,10.618,15.027,12,18.001,12c3.2,0,5.2-1.6,6-4.8c-1.2,1.6-2.6,2.2-4.2,1.8c-0.913-0.228-1.565-0.89-2.288-1.624 C16.337,6.182,14.976,4.8,12.001,4.8z M6.001,12c-3.2,0-5.2,1.6-6,4.8c1.2-1.6,2.6-2.2,4.2-1.8c0.913,0.228,1.565,0.89,2.288,1.624 c1.177,1.194,2.538,2.576,5.512,2.576c3.2,0,5.2-1.6,6-4.8c-1.2,1.6-2.6,2.2-4.2,1.8c-0.913-0.228-1.565-0.89-2.288-1.624 C10.337,13.382,8.976,12,6.001,12z"
        fill="currentColor"
      />
    </svg>
  ),
  google: (props: IconProps) => (
    <svg role="img" viewBox="0 0 24 24" {...props}>
      <path
        fill="currentColor"
        d="M12.48 10.92v3.28h7.84c-.24 1.84-.853 3.187-1.787 4.133-1.147 1.147-2.933 2.4-6.053 2.4-4.827 0-8.6-3.893-8.6-8.72s3.773-8.72 8.6-8.72c2.6 0 4.507 1.027 5.907 2.347l2.307-2.307C18.747 1.44 16.133 0 12.48 0 5.867 0 .307 5.387.307 12s5.56 12 12.173 12c3.573 0 6.267-1.173 8.373-3.36 2.16-2.16 2.84-5.213 2.84-7.667 0-.76-.053-1.467-.173-2.053H12.48z"
      />
    </svg>
  ),
  apple: (props: IconProps) => (
    <svg role="img" viewBox="0 0 24 24" {...props}>
      <path
        d="M12.152 6.896c-.948 0-2.415-1.078-3.96-1.04-2.04.027-3.91 1.183-4.961 3.014-2.117 3.675-.546 9.103 1.519 12.09 1.013 1.454 2.208 3.09 3.792 3.039 1.52-.065 2.09-.987 3.935-.987 1.831 0 2.35.987 3.96.948 1.637-.026 2.676-1.48 3.676-2.948 1.156-1.688 1.636-3.325 1.662-3.415-.039-.013-3.182-1.221-3.22-4.857-.026-3.04 2.48-4.494 2.597-4.559-1.429-2.09-3.623-2.324-4.39-2.376-2-.156-3.675 1.09-4.61 1.09zM15.53 3.83c.843-1.012 1.4-2.427 1.245-3.83-1.207.052-2.662.805-3.532 1.818-.78.896-1.454 2.338-1.273 3.714 1.338.104 2.715-.688 3.559-1.701"
        fill="currentColor"
      />
    </svg>
  ),
  paypal: (props: IconProps) => (
    <svg role="img" viewBox="0 0 24 24" {...props}>
      <path
        d="M7.076 21.337H2.47a.641.641 0 0 1-.633-.74L4.944.901C5.026.382 5.474 0 5.998 0h7.46c2.57 0 4.578.543 5.69 1.81 1.01 1.15 1.304 2.42 1.012 4.287-.023.143-.047.288-.077.437-.983 5.05-4.349 6.797-8.647 6.797h-2.19c-.524 0-.968.382-1.05.9l-1.12 7.106zm14.146-14.42a3.35 3.35 0 0 0-.607-.541c-.013.076-.026.175-.041.254-.93 4.778-4.005 7.201-9.138 7.201h-2.19a.563.563 0 0 0-.556.479l-1.187 7.527h-.506l-.24 1.516a.56.56 0 0 0 .554.647h3.882c.46 0 .85-.334.922-.788.06-.26.76-4.852.816-5.09a.932.932 0 0 1 .923-.788h.58c3.76 0 6.705-1.528 7.565-5.946.36-1.847.174-3.388-.777-4.471z"
        fill="currentColor"
      />
    </svg>
  ),
  spinner: (props: IconProps) => (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width="24"
      height="24"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      {...props}
    >
      <path d="M21 12a9 9 0 1 1-6.219-8.56" />
    </svg>
  ),
  discord: (props: IconProps) => (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 127.14 96.36"
      {...props}
    >
      <path d="M107.7 8.07A105.15 105.15 0 0 0 81.47 0a72.06 72.06 0 0 0-3.36 6.83 97.68 97.68 0 0 0-29.11 0A72.37 72.37 0 0 0 45.64 0a105.89 105.89 0 0 0-26.25 8.09C2.79 32.65-1.71 56.6.54 80.21a105.73 105.73 0 0 0 32.17 16.15 77.7 77.7 0 0 0 6.89-11.11 68.42 68.42 0 0 1-10.85-5.18c.91-.66 1.8-1.34 2.66-2a75.57 75.57 0 0 0 64.32 0c.87.71 1.76 1.39 2.66 2a68.68 68.68 0 0 1-10.87 5.19 77 77 0 0 0 6.89 11.1 105.25 105.25 0 0 0 32.19-16.14c2.64-27.38-4.51-51.11-18.9-72.15ZM42.45 65.69C36.18 65.69 31 60 31 53s5-12.74 11.43-12.74S54 46 53.89 53s-5.05 12.69-11.44 12.69Zm42.24 0C78.41 65.69 73.25 60 73.25 53s5-12.74 11.44-12.74S96.23 46 96.12 53s-5.04 12.69-11.43 12.69Z" />
    </svg>
  ),
  saml: (props: IconProps) => <Building2Icon {...props} />,
  login: (props: IconProps) => <LogInIcon {...props} />,
}

function resolveIconKey(key: string): string | undefined {
  const segments = key.split(".")
  for (let i = segments.length; i > 0; i--) {
    const subKey = segments.slice(0, i).join(".")
    if (UDFIcons[subKey]) {
      return subKey
    }
  }
  return undefined
}

/** Return a stable identity for the icon shared by action or namespace keys. */
export function getIconSource(key: string): object | string {
  const resolvedKey = resolveIconKey(key)
  if (!resolvedKey) {
    return "default"
  }
  const renderer: IconRenderer = UDFIcons[resolvedKey]
  return renderer.source ?? renderer
}

// Icon factories return a styled wrapper; preserve its props for button content.
function inlineIcon(icon: JSX.Element): JSX.Element {
  return icon.type === "div" ? <span {...icon.props} /> : icon
}

/** Render the closest matching action or namespace icon. */
export function getIcon(
  key: string,
  { inline = false, ...props }: CustomIconProps & { inline?: boolean } = {}
): JSX.Element {
  const resolvedKey = resolveIconKey(key)
  if (resolvedKey) {
    const icon = UDFIcons[resolvedKey](props)
    return inline ? inlineIcon(icon) : icon
  }

  // return default icon
  const { className, ...rest } = props
  const Wrapper = inline ? "span" : "div"
  return (
    <Wrapper
      className={cn(
        basicIconsCommon,
        "bg-muted text-muted-foreground",
        className
      )}
    >
      <BoxIcon className="size-6" {...rest} />
    </Wrapper>
  )
}
export const basicIconsCommon =
  "flex p-1 shrink-0 rounded-full items-center justify-center bg-muted"

type IconRenderer = ((props: CustomIconProps) => JSX.Element) & {
  source?: object
}

function createIconRenderer(
  Icon: (props: IconProps) => JSX.Element,
  options?: { wrapperClassName?: string; iconClassName?: string }
) {
  function renderIcon({
    className,
    iconClassName,
    flairsize: _unusedFlairSize,
    ...rest
  }: CustomIconProps) {
    return (
      <div
        className={cn(basicIconsCommon, options?.wrapperClassName, className)}
      >
        <Icon
          {...rest}
          className={cn("size-full", options?.iconClassName, iconClassName)}
        />
      </div>
    )
  }
  return Object.assign(renderIcon, { source: Icon })
}

function createCatalogIconRenderer(
  key: string,
  options?: { wrapperClassName?: string; iconClassName?: string }
) {
  const Icon = mcpCatalogProviderIcons[key]
  function renderIcon({ className, iconClassName, ...rest }: CustomIconProps) {
    return Icon({
      ...rest,
      className: cn(basicIconsCommon, options?.wrapperClassName, className),
      iconClassName: cn(options?.iconClassName, iconClassName),
    })
  }
  return Object.assign(renderIcon, { source: Icon })
}

function createColoredLucideRenderer(Icon: LucideIcon, colorClassName: string) {
  function renderIcon({
    className,
    iconClassName,
    flairsize: _unusedFlairSize,
    ...rest
  }: CustomIconProps) {
    return (
      <div className={cn(basicIconsCommon, colorClassName, className)}>
        <Icon className={iconClassName} {...rest} />
      </div>
    )
  }
  return Object.assign(renderIcon, { source: Icon })
}

/** Icon renderers keyed by registry action or namespace. */
export const UDFIcons: Record<string, (props: CustomIconProps) => JSX.Element> =
  {
    // Triggers namespace
    trigger: createColoredLucideRenderer(
      ZapIcon,
      "bg-yellow-500/10 text-yellow-600 dark:text-yellow-400"
    ),
    // Core namespace
    core: ({ className, ...rest }) => (
      <div
        className={cn(
          basicIconsCommon,
          "bg-muted text-foreground/70",
          className
        )}
      >
        <Cpu {...rest} />
      </div>
    ),
    "core.http_request": ({ className, ...rest }) => (
      <div
        className={cn(
          basicIconsCommon,
          "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400",
          className
        )}
      >
        <Globe {...rest} />
      </div>
    ),

    "core.http_paginate": ({ className, ...rest }) => (
      <div
        className={cn(
          basicIconsCommon,
          "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400",
          className
        )}
      >
        <Globe {...rest} />
      </div>
    ),
    "core.http_poll": createColoredLucideRenderer(
      Timer,
      "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400"
    ),
    "core.require": createColoredLucideRenderer(
      ListChecks,
      "bg-amber-500/10 text-amber-600 dark:text-amber-400"
    ),
    "core.transform": ({ className, ...rest }) => (
      <div
        className={cn(
          basicIconsCommon,
          "bg-fuchsia-500/10 text-fuchsia-600 dark:text-fuchsia-400",
          className
        )}
      >
        <Blend {...rest} />
      </div>
    ),
    "core.transform.scatter": ({ className, ...rest }) => (
      <div
        className={cn(
          basicIconsCommon,
          "bg-fuchsia-500/10 text-fuchsia-600 dark:text-fuchsia-400",
          className
        )}
      >
        {/* Rotate 180deg to appear upside down */}
        <SplitIcon style={{ transform: "rotate(90deg)" }} {...rest} />
      </div>
    ),
    "core.transform.gather": ({ className, ...rest }) => (
      <div
        className={cn(
          basicIconsCommon,
          "bg-fuchsia-500/10 text-fuchsia-600 dark:text-fuchsia-400",
          className
        )}
      >
        {/* Rotate 180deg to appear upside down */}
        <MergeIcon style={{ transform: "rotate(90deg)" }} {...rest} />
      </div>
    ),
    "core.loop": createColoredLucideRenderer(
      Repeat,
      "bg-orange-500/10 text-orange-600 dark:text-orange-400"
    ),
    "core.loop.start": createColoredLucideRenderer(
      IterationCw,
      "bg-orange-500/10 text-orange-600 dark:text-orange-400"
    ),
    "core.loop.end": createColoredLucideRenderer(
      CircleStop,
      "bg-orange-500/10 text-orange-600 dark:text-orange-400"
    ),
    "core.cases": ({ className, ...rest }) => (
      <div
        className={cn(
          basicIconsCommon,
          "bg-rose-500/10 text-rose-600 dark:text-rose-400",
          className
        )}
      >
        <ShieldAlert {...rest} />
      </div>
    ),

    "core.cases.create_case": createColoredLucideRenderer(
      ShieldPlus,
      "bg-rose-500/10 text-rose-600 dark:text-rose-400"
    ),
    "core.cases.update_case": createColoredLucideRenderer(
      SquarePen,
      "bg-rose-500/10 text-rose-600 dark:text-rose-400"
    ),
    "core.cases.create_comment": createColoredLucideRenderer(
      MessageCirclePlus,
      "bg-rose-500/10 text-rose-600 dark:text-rose-400"
    ),
    "core.cases.update_comment": createColoredLucideRenderer(
      MessageCircleMore,
      "bg-rose-500/10 text-rose-600 dark:text-rose-400"
    ),
    "core.cases.delete_comment": createColoredLucideRenderer(
      MessageCircleX,
      "bg-rose-500/10 text-rose-600 dark:text-rose-400"
    ),
    "core.send_email_smtp": ({ className, ...rest }) => (
      <div
        className={cn(
          basicIconsCommon,
          "bg-lime-500/10 text-lime-600 dark:text-lime-400",
          className
        )}
      >
        <SendIcon {...rest} />
      </div>
    ),
    "core.grpc": createColoredLucideRenderer(
      Network,
      "bg-cyan-500/10 text-cyan-600 dark:text-cyan-400"
    ),
    "core.ssh": createColoredLucideRenderer(
      SquareTerminal,
      "bg-slate-500/10 text-slate-600 dark:text-slate-400"
    ),
    "core.script": ({ className, ...rest }) => (
      <div
        className={cn(
          basicIconsCommon,
          "bg-purple-500/10 text-purple-600 dark:text-purple-400",
          className
        )}
      >
        <Code {...rest} />
      </div>
    ),
    "core.workflow": ({ className, ...rest }) => (
      <div
        className={cn(
          basicIconsCommon,
          "bg-violet-500/10 text-violet-600 dark:text-violet-400",
          className
        )}
      >
        <WorkflowIcon {...rest} />
      </div>
    ),
    "core.table": ({ className, ...rest }) => (
      <div
        className={cn(
          basicIconsCommon,
          "bg-sky-500/10 text-sky-600 dark:text-sky-400",
          className
        )}
      >
        <Table {...rest} />
      </div>
    ),
    "core.sql": createColoredLucideRenderer(
      DatabaseIcon,
      "bg-teal-500/10 text-teal-600 dark:text-teal-400"
    ),
    "core.duckdb": createColoredLucideRenderer(
      DatabaseIcon,
      "bg-teal-500/10 text-teal-600 dark:text-teal-400"
    ),
    tools: createIconRenderer((props: IconProps) => <BlocksIcon {...props} />),
    "tools.datadog": createIconRenderer(DatadogIcon),
    // Emailrep namespace
    "tools.emailrep": createIconRenderer(EmailrepIcon, {
      iconClassName: "h-auto w-full",
    }),
    // Sublime namespace
    "tools.sublime": createIconRenderer(EmailrepIcon, {
      iconClassName: "h-auto w-full",
    }),
    // URLScan namespace
    "tools.urlscan": createIconRenderer(UrlscanIcon),
    "tools.virustotal": createIconRenderer(VirusTotalIcon),
    "tools.wiz": createIconRenderer(WizIcon),
    "tools.opensearch": createIconRenderer(OpenSearchIcon),
    "tools.pagerduty": createIconRenderer(PagerDutyToolIcon, {
      wrapperClassName: "rounded-xl",
    }),
    "tools.fortisiem": createIconRenderer(FortinetIcon),
    "tools.gophish": createIconRenderer(GophishToolIcon, {
      wrapperClassName: "rounded-full",
      iconClassName: "h-full w-auto",
    }),
    "tools.servicenow": createIconRenderer(ServiceNowIcon),
    "tools.workday": createIconRenderer(WorkdayIcon),
    "tools.zoom": createIconRenderer(ZoomIcon),
    "tools.deel": createIconRenderer(DeelIcon),
    "tools.slack": createIconRenderer(SlackIcon),
    "tools.slack_blocks": createIconRenderer(SlackIcon),
    "tools.hubspot": createIconRenderer(HubSpotIcon),
    "tools.jira": createIconRenderer(JiraIcon),
    "tools.jira_service_management": createIconRenderer(AtlassianIcon),
    "tools.atlassian_admin": createIconRenderer(AtlassianIcon),
    "tools.github": createIconRenderer(GitHubIcon),
    "tools.microsoft_defender_endpoint": createIconRenderer(
      MicrosoftDefenderIcon
    ),
    "tools.microsoft_defender_office365": createIconRenderer(
      MicrosoftDefenderIcon
    ),
    "tools.microsoft_defender_identity": createIconRenderer(
      MicrosoftDefenderIcon
    ),
    "tools.microsoft_defender_cloud": createIconRenderer(MicrosoftDefenderIcon),
    "tools.microsoft_defender_xdr": createIconRenderer(MicrosoftDefenderIcon),
    "tools.microsoft_entra": createIconRenderer(MicrosoftEntraIcon),
    "tools.microsoft_intune": createIconRenderer(MicrosoftIntuneIcon),
    "tools.microsoft_onedrive": createIconRenderer(MicrosoftOneDriveIcon),
    "tools.microsoft_graph_sdk": createIconRenderer(MicrosoftGraphIcon),
    "tools.microsoft_graph_security": createIconRenderer(MicrosoftGraphIcon),
    "tools.microsoft_outlook": createIconRenderer(MicrosoftOutlookIcon),
    "tools.microsoft_teams": createIconRenderer(MicrosoftTeamsIcon),
    "tools.microsoft_sentinel": createIconRenderer(MicrosoftSentinelIcon),
    "tools.azure_log_analytics": createIconRenderer(AzureLogAnalyticsIcon),
    "tools.azure_devops": createIconRenderer(AzureDevOpsIcon),
    "tools.azure_app_service": createIconRenderer(AzureManagementIcon),
    "tools.azure_authorization": createIconRenderer(AzureManagementIcon),
    "tools.azure_monitor": createIconRenderer(AzureManagementIcon),
    "tools.azure_compute": createIconRenderer(AzureManagementIcon),
    "tools.azure_container_registry": createIconRenderer(AzureManagementIcon),
    "tools.azure_cosmos_db": createIconRenderer(AzureManagementIcon),
    "tools.azure_data_explorer": createIconRenderer(AzureManagementIcon),
    "tools.azure_key_vault": createIconRenderer(AzureManagementIcon),
    "tools.azure_kubernetes_service": createIconRenderer(AzureManagementIcon),
    "tools.azure_network": createIconRenderer(AzureManagementIcon),
    "tools.azure_resources": createIconRenderer(AzureManagementIcon),
    "tools.azure_storage": createIconRenderer(AzureManagementIcon),
    "tools.azure_waf": createIconRenderer(AzureManagementIcon),
    "tools.google_sheets": createIconRenderer(GoogleSheetsIcon),
    "tools.google_docs": createIconRenderer(GoogleDocsIcon),
    "tools.google_drive": createIconRenderer(GoogleDriveIcon),
    "tools.google_api": createIconRenderer(GoogleIcon),
    "tools.google_cloud_logging": createIconRenderer(GoogleCloudLoggingIcon),
    "tools.google_scc": createIconRenderer(GoogleIcon),
    "tools.google_cloud_iam": createIconRenderer(GoogleIcon),
    "tools.google_cloud_resource_manager": createIconRenderer(GoogleIcon),
    "tools.google_cloud_asset": createIconRenderer(GoogleIcon),
    "tools.google_cloud_api_keys": createIconRenderer(GoogleIcon),
    "tools.google_cloud_functions": createIconRenderer(GoogleIcon),
    "tools.google_cloud_run": createIconRenderer(GoogleIcon),
    "tools.google_kubernetes_engine": createIconRenderer(GoogleIcon),
    "tools.google_cloud_sql": createIconRenderer(GoogleIcon),
    "tools.google_cloud_armor": createIconRenderer(GoogleIcon),
    "tools.google_cloud_storage": createIconRenderer(GoogleIcon),
    "tools.google_compute_engine": createIconRenderer(GoogleIcon),
    "tools.gmail": createIconRenderer(GmailIcon),
    "tools.google_slides": createIconRenderer(GoogleSlidesIcon),
    "tools.google_forms": createIconRenderer(GoogleFormsIcon),
    "tools.google_vault": createIconRenderer(GoogleVaultIcon),
    "tools.google_directory": createIconRenderer(GoogleIcon),
    "tools.google_reports": createIconRenderer(GoogleIcon),
    "tools.google_alert_center": createIconRenderer(GoogleIcon),
    "tools.google_chrome_management": createIconRenderer(GoogleIcon),
    "tools.google_chrome_policy": createIconRenderer(GoogleIcon),
    // Existing vendor marks reused across additional namespaces
    "tools.alertmedia": createIconRenderer(AlertMediaIcon),
    "tools.amazon_s3": createIconRenderer(AwsIcon),
    "tools.ansible": createIconRenderer(AnsibleIcon),
    "tools.aws_boto3": createIconRenderer(AwsIcon),
    "tools.amazon_ec2": createIconRenderer(AwsIcon),
    "tools.amazon_ecs": createIconRenderer(AwsIcon),
    "tools.amazon_eks": createIconRenderer(AwsIcon),
    "tools.amazon_bedrock": createIconRenderer(AwsIcon),
    "tools.amazon_guardduty": createIconRenderer(AwsIcon),
    "tools.amazon_rds": createIconRenderer(AwsIcon),
    "tools.amazon_redshift": createIconRenderer(AwsIcon),
    "tools.aws_auto_scaling": createIconRenderer(AwsIcon),
    "tools.aws_cloudtrail": createIconRenderer(AwsIcon),
    "tools.aws_cloudwatch_logs": createIconRenderer(AwsIcon),
    "tools.aws_codebuild": createIconRenderer(AwsIcon),
    "tools.aws_config": createIconRenderer(AwsIcon),
    "tools.aws_identity_center": createIconRenderer(AwsIcon),
    "tools.aws_organizations": createIconRenderer(AwsIcon),
    "tools.aws_secrets_manager": createIconRenderer(AwsIcon),
    "tools.aws_elastic_load_balancing": createIconRenderer(AwsIcon),
    "tools.aws_iam": createIconRenderer(AwsIcon),
    "tools.aws_kms": createIconRenderer(AwsIcon),
    "tools.aws_lambda": createIconRenderer(AwsIcon),
    "tools.aws_resource_groups_tagging": createIconRenderer(AwsIcon),
    "tools.aws_waf": createIconRenderer(AwsIcon),
    "tools.exa": createIconRenderer(ExaIcon),
    "tools.linear": createIconRenderer(LinearIcon),
    "tools.notion": createIconRenderer(NotionIcon),
    "tools.1password": createIconRenderer(OnePasswordIcon),
    "tools.1password_sdk": createIconRenderer(OnePasswordIcon),
    "tools.okta": createIconRenderer(OktaIcon),
    "tools.okta_oar": createIconRenderer(OktaIcon),
    "tools.okta_sdk": createIconRenderer(OktaIcon),
    "tools.pan_os": createIconRenderer(PaloAltoIcon),
    "tools.pan_prisma": createIconRenderer(PaloAltoIcon),
    "tools.pan_strata": createIconRenderer(PaloAltoIcon),
    "tools.pan_xsiam": createIconRenderer(PaloAltoIcon),
    "tools.proofpoint_tap": createIconRenderer(ProofpointIcon),
    "tools.proofpoint_threat_protection": createIconRenderer(ProofpointIcon),
    "tools.push_security": createIconRenderer(PushSecurityIcon),
    "tools.runreveal": createIconRenderer(RunRevealIcon),
    "tools.spur": createIconRenderer(SpurIcon),
    "tools.swif": createIconRenderer(SwifIcon),
    "tools.trend_vision_one": createIconRenderer(TrendMicroIcon),
    "tools.sentry": createIconRenderer(SentryIcon),
    "tools.slack_sdk": createIconRenderer(SlackIcon),
    "tools.typesafe": createIconRenderer(TypeSafeIcon, {
      iconClassName: "text-[#1E1E1E] dark:text-white",
    }),
    "tools.terraform": createIconRenderer(TerraformIcon),
    "tools.vercel_security": createIconRenderer(VercelIcon),
    "tools.x": createIconRenderer(Icons.twitter, {
      iconClassName: "fill-current",
    }),
    // New brand marks
    "tools.confluence": createIconRenderer(ConfluenceIcon),
    "tools.cribl": createIconRenderer(CriblIcon),
    "tools.sysdig": createIconRenderer(SysdigIcon),
    "tools.databricks": createIconRenderer(DatabricksIcon),
    "tools.databricks_sdk": createIconRenderer(DatabricksIcon),
    "tools.google_maps": createIconRenderer(GoogleMapsIcon),
    "tools.hackerone": createIconRenderer(HackerOneIcon),
    "tools.hibp": createIconRenderer(HaveIBeenPwnedIcon),
    "tools.kubernetes_sdk": createIconRenderer(KubernetesIcon),
    "tools.minio": createIconRenderer(MinioIcon),
    "tools.pymongo": createIconRenderer(MongoDbIcon),
    "tools.recorded_future": createIconRenderer(RecordedFutureIcon),
    "tools.snowflake": createIconRenderer(SnowflakeIcon),
    "tools.zendesk": createIconRenderer(ZendeskIcon),
    "tools.flashpoint": createCatalogIconRenderer("flashpoint_mcp"),
    "tools.gurucul": createCatalogIconRenderer("gurucul", {
      wrapperClassName: "dark:bg-white",
    }),
    "tools.salesforce": createCatalogIconRenderer("salesforce_mcp"),
    "tools.spycloud": createCatalogIconRenderer("spycloud_mcp"),
    // MCP catalog raster brand marks reused for tool namespaces
    "tools.cloudflare_sdk": createCatalogIconRenderer("cloudflare_mcp"),
    "tools.cloudflare_waf": createCatalogIconRenderer("cloudflare_mcp"),
    "tools.cloudflare_accounts": createCatalogIconRenderer("cloudflare_mcp"),
    "tools.cloudflare_zones": createCatalogIconRenderer("cloudflare_mcp"),
    "tools.cloudflare_zero_trust": createCatalogIconRenderer("cloudflare_mcp"),
    "tools.coralogix": createCatalogIconRenderer("coralogix_mcp"),
    "tools.crowdstrike": createCatalogIconRenderer("crowdstrike_falcon_mcp"),
    "tools.falconpy": createCatalogIconRenderer("crowdstrike_falcon_mcp"),
    "tools.elastic_security": createCatalogIconRenderer("elastic_mcp"),
    "tools.logrhythm": createCatalogIconRenderer("exabeam_mcp"),
    "tools.elasticsearch": createCatalogIconRenderer("elastic_mcp"),
    "tools.greynoise": createCatalogIconRenderer("greynoise_mcp"),
    "tools.incident_io": createCatalogIconRenderer("incident_io_mcp"),
    "tools.iru": createCatalogIconRenderer("iru_mcp"),
    "tools.jamf": createCatalogIconRenderer("jamf_mcp"),
    "tools.opencti": createCatalogIconRenderer("opencti_mcp"),
    "tools.panther": createCatalogIconRenderer("panther_mcp"),
    "tools.rootly": createCatalogIconRenderer("rootly_mcp"),
    "tools.sentinel_one": createCatalogIconRenderer("sentinelone_mcp"),
    "tools.splunk": createCatalogIconRenderer("splunk_mcp"),
    "tools.google_chronicle": createCatalogIconRenderer(
      "google_cloud_secops_mcp"
    ),
    "tools.rapid7": createCatalogIconRenderer("rapid7_mcp"),
    "tools.gitlab": createCatalogIconRenderer("gitlab_mcp"),
    "tools.misp": createCatalogIconRenderer("misp_mcp"),
    "tools.scanner": createCatalogIconRenderer("scanner_mcp"),
    // Semantic lucide fallbacks (no clean brand mark available)
    "tools.abuseipdb": createColoredLucideRenderer(
      ShieldBan,
      "bg-red-500/10 text-red-600 dark:text-red-400"
    ),
    "tools.anyrun": createColoredLucideRenderer(
      CirclePlay,
      "bg-amber-500/10 text-amber-600 dark:text-amber-400"
    ),
    "tools.caldera": createColoredLucideRenderer(
      Swords,
      "bg-red-500/10 text-red-600 dark:text-red-400"
    ),
    "tools.censys": createColoredLucideRenderer(
      Telescope,
      "bg-cyan-500/10 text-cyan-600 dark:text-cyan-400"
    ),
    "tools.cisa_kev": createColoredLucideRenderer(
      Landmark,
      "bg-red-500/10 text-red-600 dark:text-red-400"
    ),
    "tools.crowdsec": createColoredLucideRenderer(
      Users,
      "bg-sky-500/10 text-sky-600 dark:text-sky-400"
    ),
    "tools.dehashed": createColoredLucideRenderer(
      UserSearch,
      "bg-amber-500/10 text-amber-600 dark:text-amber-400"
    ),
    "tools.domscan": createColoredLucideRenderer(
      GlobeLock,
      "bg-blue-500/10 text-blue-600 dark:text-blue-400"
    ),
    "tools.first_epss": createColoredLucideRenderer(
      Gauge,
      "bg-violet-500/10 text-violet-600 dark:text-violet-400"
    ),
    "tools.fleetdm": createColoredLucideRenderer(
      Laptop,
      "bg-indigo-500/10 text-indigo-600 dark:text-indigo-400"
    ),
    "tools.freshservice": createColoredLucideRenderer(
      Headset,
      "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400"
    ),
    "tools.gitguardian": createColoredLucideRenderer(
      FileKey,
      "bg-amber-500/10 text-amber-600 dark:text-amber-400"
    ),
    "tools.hackernews": createColoredLucideRenderer(
      Newspaper,
      "bg-orange-500/10 text-orange-600 dark:text-orange-400"
    ),
    "tools.hudsonrock": createColoredLucideRenderer(
      MonitorX,
      "bg-amber-500/10 text-amber-600 dark:text-amber-400"
    ),
    "tools.hunter": createColoredLucideRenderer(
      MailSearch,
      "bg-blue-500/10 text-blue-600 dark:text-blue-400"
    ),
    "tools.hybrid_analysis": createColoredLucideRenderer(
      Microscope,
      "bg-violet-500/10 text-violet-600 dark:text-violet-400"
    ),
    "tools.ipinfo": createColoredLucideRenderer(
      MapPin,
      "bg-cyan-500/10 text-cyan-600 dark:text-cyan-400"
    ),
    "tools.ldap": createColoredLucideRenderer(
      FolderTree,
      "bg-blue-500/10 text-blue-600 dark:text-blue-400"
    ),
    "tools.leakcheck": createColoredLucideRenderer(
      KeyRound,
      "bg-amber-500/10 text-amber-600 dark:text-amber-400"
    ),
    "tools.malwarebazaar": createColoredLucideRenderer(
      Biohazard,
      "bg-red-500/10 text-red-600 dark:text-red-400"
    ),
    "tools.netapi": createColoredLucideRenderer(
      ShieldBan,
      "bg-indigo-500/10 text-indigo-600 dark:text-indigo-400"
    ),
    "tools.openphish": createColoredLucideRenderer(
      FishSymbol,
      "bg-rose-500/10 text-rose-600 dark:text-rose-400"
    ),
    "tools.osv": createColoredLucideRenderer(
      Bug,
      "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400"
    ),
    "tools.phishlabs": createColoredLucideRenderer(
      Fish,
      "bg-orange-500/10 text-orange-600 dark:text-orange-400"
    ),
    "tools.pipe0": createColoredLucideRenderer(
      Waypoints,
      "bg-purple-500/10 text-purple-600 dark:text-purple-400"
    ),
    "tools.project_discovery": createColoredLucideRenderer(
      Crosshair,
      "bg-indigo-500/10 text-indigo-600 dark:text-indigo-400"
    ),
    "tools.rippling": createColoredLucideRenderer(
      BriefcaseBusiness,
      "bg-purple-500/10 text-purple-600 dark:text-purple-400"
    ),
    "tools.shodan": createColoredLucideRenderer(
      Server,
      "bg-sky-500/10 text-sky-600 dark:text-sky-400"
    ),
    "tools.socket": createColoredLucideRenderer(
      Boxes,
      "bg-teal-500/10 text-teal-600 dark:text-teal-400"
    ),
    "tools.tavily": createColoredLucideRenderer(
      Search,
      "bg-blue-500/10 text-blue-600 dark:text-blue-400"
    ),
    "tools.tenable_sc": createColoredLucideRenderer(
      ScanSearch,
      "bg-sky-500/10 text-sky-600 dark:text-sky-400"
    ),
    "tools.threatfox": createColoredLucideRenderer(
      Fingerprint,
      "bg-red-500/10 text-red-600 dark:text-red-400"
    ),
    "tools.threatstream": createIconRenderer(AnomaliIcon),
    "tools.urlhaus": createColoredLucideRenderer(
      Link,
      "bg-rose-500/10 text-rose-600 dark:text-rose-400"
    ),
    "tools.wazuh": createIconRenderer(WazuhIcon),
    // AI namespace
    ai: createColoredLucideRenderer(Sparkles, "bg-primary/10 text-primary"),
    "ai.agent": createColoredLucideRenderer(
      MousePointerClick,
      "bg-primary/10 text-primary"
    ),
    "ai.preset_agent": createColoredLucideRenderer(
      MousePointerClick,
      "bg-primary/10 text-primary"
    ),
    "ai.slackbot": createIconRenderer(SlackIcon),
    "internal.slack": createIconRenderer(SlackIcon),
  }

/**
 * Icons for providers.
 *
 * @example
 * <ProviderIcon providerId="microsoft" />
 * <ProviderIcon providerId="google" />
 * <ProviderIcon providerId="github" />
 */
export const providerIcons: Record<
  string,
  (props: CustomIconProps) => JSX.Element
> = {
  microsoft_graph: ({ className, ...rest }) => (
    <div className={className}>
      <MicrosoftGraphIcon {...rest} />
    </div>
  ),
  microsoft_graph_security: ({ className, ...rest }) => (
    <div className={className}>
      <MicrosoftGraphIcon {...rest} />
    </div>
  ),
  microsoft_outlook: ({ className, ...rest }) => (
    <div className={className}>
      <MicrosoftOutlookIcon {...rest} />
    </div>
  ),
  microsoft_defender: ({ className, ...rest }) => (
    <div className={className}>
      <MicrosoftDefenderIcon {...rest} />
    </div>
  ),
  microsoft_defender_endpoint: ({ className, ...rest }) => (
    <div className={className}>
      <MicrosoftDefenderIcon {...rest} />
    </div>
  ),
  microsoft_defender_xdr: ({ className, ...rest }) => (
    <div className={className}>
      <MicrosoftDefenderIcon {...rest} />
    </div>
  ),
  microsoft_entra: ({ className, ...rest }) => (
    <div className={className}>
      <MicrosoftEntraIcon {...rest} />
    </div>
  ),
  microsoft_intune: ({ className, ...rest }) => (
    <div className={className}>
      <MicrosoftIntuneIcon {...rest} />
    </div>
  ),
  microsoft_onedrive: ({ className, ...rest }) => (
    <div className={className}>
      <MicrosoftOneDriveIcon {...rest} />
    </div>
  ),
  microsoft_teams: ({ className, ...rest }) => (
    <div className={className}>
      <MicrosoftTeamsIcon {...rest} />
    </div>
  ),
  microsoft_sentinel: ({ className, ...rest }) => (
    <div className={className}>
      <MicrosoftSentinelIcon {...rest} />
    </div>
  ),
  azure_log_analytics: ({ className, ...rest }) => (
    <div className={className}>
      <AzureLogAnalyticsIcon {...rest} />
    </div>
  ),
  azure_devops: ({ className, ...rest }) => (
    <div className={className}>
      <AzureDevOpsIcon {...rest} />
    </div>
  ),
  azure_management: ({ className, ...rest }) => (
    <div className={className}>
      <AzureManagementIcon {...rest} />
    </div>
  ),
  google: ({ className, ...rest }) => (
    <div className={className}>
      <GoogleIcon {...rest} />
    </div>
  ),
  microsoft: ({ className, ...rest }) => (
    <div className={className}>
      <MicrosoftIcon {...rest} />
    </div>
  ),
  openai: ({ className, ...rest }) => (
    <div className={className}>
      <OpenAIIcon {...rest} />
    </div>
  ),
  anthropic: ({ className, ...rest }) => (
    <div className={className}>
      <ClaudeIcon {...rest} />
    </div>
  ),
  "amazon-bedrock": ({ className, ...rest }) => (
    <div className={className}>
      <AwsIcon {...rest} />
    </div>
  ),
  mistral: ({ className, ...rest }) => (
    <div className={className}>
      <MistralIcon {...rest} />
    </div>
  ),
  ollama: ({ className, ...rest }) => (
    <div className={className}>
      <OllamaIcon {...rest} />
    </div>
  ),
  vllm: ({ className, ...rest }) => (
    <div className={className}>
      <VllmIcon {...rest} />
    </div>
  ),
  litellm: ({ className }) => (
    <div className={className}>
      <LiteLLMIcon className="size-full object-contain" />
    </div>
  ),
  openrouter: ({ className, ...rest }) => (
    <div className={className}>
      <OpenRouterIcon {...rest} />
    </div>
  ),
  "manual-custom-source": ({ className, ...rest }) => (
    <div className={className}>
      <Sparkles {...rest} />
    </div>
  ),
  google_docs: ({ className, ...rest }) => (
    <div className={className}>
      <GoogleDocsIcon {...rest} />
    </div>
  ),
  google_drive: ({ className, ...rest }) => (
    <div className={className}>
      <GoogleDriveIcon {...rest} />
    </div>
  ),
  google_sheets: ({ className, ...rest }) => (
    <div className={className}>
      <GoogleSheetsIcon {...rest} />
    </div>
  ),
  google_gmail: ({ className, ...rest }) => (
    <div className={className}>
      <GmailIcon {...rest} />
    </div>
  ),
  google_admin: ({ className, ...rest }) => (
    <div className={className}>
      <GoogleIcon {...rest} />
    </div>
  ),
  google_cloud_logging: ({ className, ...rest }) => (
    <div className={className}>
      <GoogleCloudLoggingIcon {...rest} />
    </div>
  ),
  google_slides: ({ className, ...rest }) => (
    <div className={className}>
      <GoogleSlidesIcon {...rest} />
    </div>
  ),
  google_forms: ({ className, ...rest }) => (
    <div className={className}>
      <GoogleFormsIcon {...rest} />
    </div>
  ),
  google_vault: ({ className, ...rest }) => (
    <div className={className}>
      <GoogleVaultIcon {...rest} />
    </div>
  ),
  github: ({ className, ...rest }) => (
    <div className={className}>
      <GitHubIcon {...rest} />
    </div>
  ),
  github_app: ({ className, ...rest }) => (
    <div className={className}>
      <GitHubIcon {...rest} />
    </div>
  ),
  atlassian: ({ className, ...rest }) => (
    <div className={className}>
      <AtlassianIcon {...rest} />
    </div>
  ),
  servicenow: ({ className, ...rest }) => (
    <div className={className}>
      <ServiceNowIcon {...rest} />
    </div>
  ),
  workday: ({ className, ...rest }) => (
    <div className={className}>
      <WorkdayIcon {...rest} />
    </div>
  ),
  salesforce: ({ className, ...rest }) => (
    <div className={className}>
      <SalesforceIcon {...rest} />
    </div>
  ),
  deel: ({ className, ...rest }) => (
    <div className={className}>
      <DeelIcon {...rest} />
    </div>
  ),
  zoom: ({ className, ...rest }) => (
    <div className={className}>
      <ZoomIcon {...rest} />
    </div>
  ),
  databricks: ({ className, ...rest }) => (
    <div className={className}>
      <DatabricksIcon {...rest} />
    </div>
  ),
  hubspot: ({ className, ...rest }) => (
    <div className={className}>
      <HubSpotIcon {...rest} />
    </div>
  ),
  typesafe: ({ className, iconClassName, ...rest }) => (
    <div className={className}>
      <TypeSafeIcon
        {...rest}
        className={cn("text-[#1E1E1E] dark:text-white", iconClassName)}
      />
    </div>
  ),
  snowflake: ({ className, ...rest }) => (
    <div className={className}>
      <SnowflakeIcon {...rest} />
    </div>
  ),
  pan_strata: ({ className, ...rest }) => (
    <div className={className}>
      <PaloAltoIcon {...rest} />
    </div>
  ),
  cribl: ({ className, ...rest }) => (
    <div className={className}>
      <CriblIcon {...rest} />
    </div>
  ),
  sysdig: ({ className, ...rest }) => (
    <div className={className}>
      <SysdigIcon {...rest} />
    </div>
  ),
  proofpoint_threat_protection: ({ className, ...rest }) => (
    <div className={className}>
      <ProofpointIcon {...rest} />
    </div>
  ),
  jamf: createCatalogIconRenderer("jamf_mcp"),
  coralogix: createCatalogIconRenderer("coralogix_mcp"),
  exabeam: createCatalogIconRenderer("exabeam_mcp"),
  logrhythm: createCatalogIconRenderer("exabeam_mcp"),
  google_chronicle: createCatalogIconRenderer("google_cloud_secops_mcp"),
  rapid7: createCatalogIconRenderer("rapid7_mcp"),
  zendesk: ({ className, ...rest }) => (
    <div className={className}>
      <ZendeskIcon {...rest} />
    </div>
  ),
  slack: ({ className, iconClassName, flairsize: _ignored, ...rest }) => (
    <div className={cn("!rounded-sm", className)}>
      <SlackIcon {...rest} className={cn("size-full", iconClassName)} />
    </div>
  ),
  custom: ({ className, ...rest }) => (
    <div className={className}>
      <Plug2 {...rest} />
    </div>
  ),
  jira_mcp: (props) => <JiraIcon {...props} />,
  ...mcpCatalogProviderIcons,
}

const mcpProviderIconAliases: Record<string, string> = {
  "github-copilot": "github_mcp",
  github: "github_mcp",
  jira: "jira_mcp",
  "secure-annex": "secureannex_mcp",
  "secure-annex-mcp": "secureannex_mcp",
  secureannex: "secureannex_mcp",
  "secureannex-mcp": "secureannex_mcp",
}

/** Map a model provider to its shared provider icon. */
export function getModelProviderIconId(provider: string): string {
  switch (provider) {
    case "anthropic":
      return "anthropic"
    case "azure_ai":
    case "azure_openai":
      return "microsoft"
    case "bedrock":
      return "amazon-bedrock"
    case "gemini":
    case "vertex_ai":
      return "google"
    case "mistral":
      return "mistral"
    case "openai":
      return "openai"
    case "litellm":
    case "ollama":
    case "openrouter":
    case "vllm":
      return provider
    default:
      return "custom"
  }
}

export function getMcpProviderIconId(slug: string | null | undefined): string {
  if (!slug) {
    return "custom"
  }

  const normalized = slug.toLowerCase()
  const underscored = normalized.replace(/-/g, "_")
  const candidates = [
    mcpProviderIconAliases[normalized],
    normalized,
    underscored,
  ]

  const mcpMatch = underscored.match(/^(.*?)(?:_?mcp)$/)
  if (mcpMatch?.[1]) {
    const base = mcpMatch[1]
    candidates.push(`${base}_mcp`)
    candidates.push(`${base.replace(/_/g, "")}_mcp`)
  } else {
    candidates.push(`${underscored}_mcp`)
    candidates.push(`${underscored.replace(/_/g, "")}_mcp`)
  }

  return (
    candidates.find((candidate): candidate is string =>
      Boolean(candidate && providerIcons[candidate])
    ) ?? "custom"
  )
}

/** Render a provider badge, optionally with phrasing content for use in buttons. */
export function ProviderIcon({
  providerId,
  className,
  inline = false,
  ...rest
}: {
  providerId: string
  className?: string
  inline?: boolean
}) {
  const Icon = providerIcons[providerId] ?? providerIcons["custom"]
  const props = {
    className: cn(
      "flex shrink-0 items-center justify-center overflow-hidden rounded-sm bg-muted p-1",
      className
    ),
    ...rest,
  }
  if (inline) return inlineIcon(Icon(props))
  return <Icon {...props} />
}

/**
 * Icons for secrets (credential types).
 * Maps secret names to their respective icons.
 */
export const secretIcons: Record<
  string,
  (props: CustomIconProps) => JSX.Element
> = {
  gmail: ({ className, ...rest }) => (
    <div className={className}>
      <GmailIcon {...rest} />
    </div>
  ),
  okta: ({ className, ...rest }) => (
    <div className={className}>
      <OktaIcon {...rest} />
    </div>
  ),
  slack: ({ className, iconClassName, flairsize: _ignored, ...rest }) => (
    <div className={cn("!rounded-sm", className)}>
      <SlackIcon {...rest} className={cn("size-full", iconClassName)} />
    </div>
  ),
  servicenow: ({ className, ...rest }) => (
    <div className={className}>
      <ServiceNowIcon {...rest} />
    </div>
  ),
  workday: ({ className, ...rest }) => (
    <div className={className}>
      <WorkdayIcon {...rest} />
    </div>
  ),
  salesforce: ({ className, ...rest }) => (
    <div className={className}>
      <SalesforceIcon {...rest} />
    </div>
  ),
  deel: ({ className, ...rest }) => (
    <div className={className}>
      <DeelIcon {...rest} />
    </div>
  ),
  zoom: ({ className, ...rest }) => (
    <div className={className}>
      <ZoomIcon {...rest} />
    </div>
  ),
  github: ({ className, ...rest }) => (
    <div className={className}>
      <GitHubIcon {...rest} />
    </div>
  ),
  hubspot: ({ className, ...rest }) => (
    <div className={className}>
      <HubSpotIcon {...rest} />
    </div>
  ),
  openai: ({ className, ...rest }) => (
    <div className={className}>
      <OpenAIIcon {...rest} />
    </div>
  ),
  jira: ({ className, ...rest }) => (
    <div className={className}>
      <JiraIcon {...rest} />
    </div>
  ),
  atlassian_admin: ({ className, ...rest }) => (
    <div className={className}>
      <AtlassianIcon {...rest} />
    </div>
  ),
  pan_os: ({ className, ...rest }) => (
    <div className={className}>
      <PaloAltoIcon {...rest} />
    </div>
  ),
  pan_prisma: ({ className, ...rest }) => (
    <div className={className}>
      <PaloAltoIcon {...rest} />
    </div>
  ),
  pan_xsiam: ({ className, ...rest }) => (
    <div className={className}>
      <PaloAltoIcon {...rest} />
    </div>
  ),
  fortisiem: ({ className, ...rest }) => (
    <div className={className}>
      <FortinetIcon {...rest} />
    </div>
  ),
  proofpoint_tap: ({ className, ...rest }) => (
    <div className={className}>
      <ProofpointIcon {...rest} />
    </div>
  ),
  spur: ({ className, ...rest }) => (
    <div className={className}>
      <SpurIcon {...rest} />
    </div>
  ),
  push_security: ({ className, ...rest }) => (
    <div className={className}>
      <PushSecurityIcon {...rest} />
    </div>
  ),
  swif: ({ className, ...rest }) => (
    <div className={className}>
      <SwifIcon {...rest} />
    </div>
  ),
  trend_vision_one: ({ className, ...rest }) => (
    <div className={className}>
      <TrendMicroIcon {...rest} />
    </div>
  ),
  incident_io: createCatalogIconRenderer("incident_io_mcp"),
  incident_io_alert_source: createCatalogIconRenderer("incident_io_mcp"),
  jamf: createCatalogIconRenderer("jamf_mcp"),
  coralogix: createCatalogIconRenderer("coralogix_mcp"),
  exabeam: createCatalogIconRenderer("exabeam_mcp"),
  logrhythm: createCatalogIconRenderer("exabeam_mcp"),
  opencti: createCatalogIconRenderer("opencti_mcp"),
  iru: createCatalogIconRenderer("iru_mcp"),
  datadog: ({ className, ...rest }) => (
    <div className={className}>
      <DatadogIcon {...rest} />
    </div>
  ),
  sentry: ({ className, ...rest }) => (
    <div className={className}>
      <SentryIcon {...rest} />
    </div>
  ),
  sql: ({ className, ...rest }) => (
    <div className={className}>
      <DatabaseIcon {...rest} />
    </div>
  ),
  smtp: ({ className, ...rest }) => (
    <div className={className}>
      <SendIcon {...rest} />
    </div>
  ),
  notion: ({ className, ...rest }) => (
    <div className={className}>
      <NotionIcon {...rest} />
    </div>
  ),
  onepassword: ({ className, ...rest }) => (
    <div className={className}>
      <OnePasswordIcon {...rest} />
    </div>
  ),
  onepassword_events: ({ className, ...rest }) => (
    <div className={className}>
      <OnePasswordIcon {...rest} />
    </div>
  ),
  linear: ({ className, ...rest }) => (
    <div className={className}>
      <LinearIcon {...rest} />
    </div>
  ),
  google: ({ className, ...rest }) => (
    <div className={className}>
      <GoogleIcon {...rest} />
    </div>
  ),
  microsoft: ({ className, ...rest }) => (
    <div className={className}>
      <MicrosoftIcon {...rest} />
    </div>
  ),
  anthropic: ({ className, ...rest }) => (
    <div className={className}>
      <ClaudeIcon {...rest} />
    </div>
  ),
  gemini: ({ className, ...rest }) => (
    <div className={className}>
      <GoogleIcon {...rest} />
    </div>
  ),
  mistral: ({ className, ...rest }) => (
    <div className={className}>
      <MistralIcon {...rest} />
    </div>
  ),
  "custom-model-provider": ({ className, ...rest }) => (
    <div className={className}>
      <Sparkles {...rest} />
    </div>
  ),
  terraform: ({ className, ...rest }) => (
    <div className={className}>
      <TerraformIcon {...rest} />
    </div>
  ),
  pagerduty: ({ className, ...rest }) => (
    <div className={className}>
      <PagerDutyIcon {...rest} />
    </div>
  ),
  exa: ({ className, ...rest }) => (
    <div className={className}>
      <ExaIcon {...rest} />
    </div>
  ),
  alertmedia: ({ className, ...rest }) => (
    <div className={className}>
      <AlertMediaIcon {...rest} />
    </div>
  ),
  gophish: ({ className, ...rest }) => (
    <div className={className}>
      <GophishIcon {...rest} />
    </div>
  ),
  databricks: ({ className, ...rest }) => (
    <div className={className}>
      <DatabricksIcon {...rest} />
    </div>
  ),
  typesafe: ({ className, iconClassName, ...rest }) => (
    <div className={className}>
      <TypeSafeIcon
        {...rest}
        className={cn("text-[#1E1E1E] dark:text-white", iconClassName)}
      />
    </div>
  ),
  snowflake: ({ className, ...rest }) => (
    <div className={className}>
      <SnowflakeIcon {...rest} />
    </div>
  ),
  zendesk: ({ className, ...rest }) => (
    <div className={className}>
      <ZendeskIcon {...rest} />
    </div>
  ),
  // Default fallback using KeyRound icon
  default: ({ className, ...rest }) => (
    <div className={className}>
      <KeyRound {...rest} />
    </div>
  ),
}

/**
 * Find the integration icon for a credential without a dedicated badge.
 *
 * Tries the `tools.<secretName>` namespace, then the actions that use the
 * secret. Generic namespace icons (such as `tools`) are ignored.
 */
function resolveSecretActionIconKey(
  secretName: string,
  actions: readonly string[]
): string | undefined {
  for (const key of [`tools.${secretName}`, ...actions]) {
    const resolvedKey = resolveIconKey(key)
    if (resolvedKey?.startsWith("tools.")) {
      return resolvedKey
    }
  }
  return undefined
}

/**
 * Render a credential badge.
 *
 * Falls back to the icon of the integration that uses the secret, then to a
 * generic key icon.
 */
export function SecretIcon({
  secretName,
  actions = [],
  className,
  ...rest
}: {
  secretName: string
  actions?: readonly string[]
  className?: string
}) {
  const Icon = secretIcons[secretName]
  if (!Icon) {
    const actionIconKey = resolveSecretActionIconKey(secretName, actions)
    if (actionIconKey) {
      return UDFIcons[actionIconKey]({
        className: cn("overflow-hidden rounded-sm", className),
        ...rest,
      })
    }
  }
  const FallbackIcon = Icon ?? secretIcons["default"]
  return (
    <FallbackIcon
      className={cn(
        "flex shrink-0 items-center justify-center overflow-hidden rounded-sm bg-muted p-1",
        className
      )}
      {...rest}
    />
  )
}

export function GenericWorkflowIcon({ className, ...rest }: IconProps) {
  return (
    <div className={cn(basicIconsCommon, className)}>
      <WorkflowIcon {...rest} />
    </div>
  )
}

export function ClaudeIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width="256"
      height="257"
      preserveAspectRatio="xMidYMid"
      viewBox="0 0 256 257"
      className={className}
      {...rest}
    >
      <path
        fill="#D97757"
        d="m50.228 170.321 50.357-28.257.843-2.463-.843-1.361h-2.462l-8.426-.518-28.775-.778-24.952-1.037-24.175-1.296-6.092-1.297L0 125.796l.583-3.759 5.12-3.434 7.324.648 16.202 1.101 24.304 1.685 17.629 1.037 26.118 2.722h4.148l.583-1.685-1.426-1.037-1.101-1.037-25.147-17.045-27.22-18.017-14.258-10.37-7.713-5.25-3.888-4.925-1.685-10.758 7-7.713 9.397.649 2.398.648 9.527 7.323 20.35 15.75L94.817 91.9l3.889 3.24 1.555-1.102.195-.777-1.75-2.917-14.453-26.118-15.425-26.572-6.87-11.018-1.814-6.61c-.648-2.723-1.102-4.991-1.102-7.778l7.972-10.823L71.42 0 82.05 1.426l4.472 3.888 6.61 15.101 10.694 23.786 16.591 32.34 4.861 9.592 2.592 8.879.973 2.722h1.685v-1.556l1.36-18.211 2.528-22.36 2.463-28.776.843-8.1 4.018-9.722 7.971-5.25 6.222 2.981 5.12 7.324-.713 4.73-3.046 19.768-5.962 30.98-3.889 20.739h2.268l2.593-2.593 10.499-13.934 17.628-22.036 7.778-8.749 9.073-9.657 5.833-4.601h11.018l8.1 12.055-3.628 12.443-11.342 14.388-9.398 12.184-13.48 18.147-8.426 14.518.778 1.166 2.01-.194 30.46-6.481 16.462-2.982 19.637-3.37 8.88 4.148.971 4.213-3.5 8.62-20.998 5.184-24.628 4.926-36.682 8.685-.454.324.519.648 16.526 1.555 7.065.389h17.304l32.21 2.398 8.426 5.574 5.055 6.805-.843 5.184-12.962 6.611-17.498-4.148-40.83-9.721-14-3.5h-1.944v1.167l11.666 11.406 21.387 19.314 26.767 24.887 1.36 6.157-3.434 4.86-3.63-.518-23.526-17.693-9.073-7.972-20.545-17.304h-1.36v1.814l4.73 6.935 25.017 37.59 1.296 11.536-1.814 3.76-6.481 2.268-7.13-1.297-14.647-20.544-15.1-23.138-12.185-20.739-1.49.843-7.194 77.448-3.37 3.953-7.778 2.981-6.48-4.925-3.436-7.972 3.435-15.749 4.148-20.544 3.37-16.333 3.046-20.285 1.815-6.74-.13-.454-1.49.194-15.295 20.999-23.267 31.433-18.406 19.702-4.407 1.75-7.648-3.954.713-7.064 4.277-6.286 25.47-32.405 15.36-20.092 9.917-11.6-.065-1.686h-.583L44.07 198.125l-12.055 1.555-5.185-4.86.648-7.972 2.463-2.593 20.35-13.999-.064.065Z"
      />
    </svg>
  )
}

export function MistralIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      viewBox="0 0 24 24"
      role="img"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      {...rest}
    >
      <path
        fill="#FA520F"
        d="M17.143 3.429v3.428h-3.429v3.429h-3.428V6.857H6.857V3.43H3.43v13.714H0v3.428h10.286v-3.428H6.857v-3.429h3.429v3.429h3.429v-3.429h3.428v3.429h-3.428v3.428H24v-3.428h-3.43V3.429z"
      />
    </svg>
  )
}

/** Generic shield mark for Bitwarden Secrets Manager (not the vendor logo). */
export function BitwardenIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      viewBox="0 0 40 40"
      role="img"
      className={className}
      xmlns="http://www.w3.org/2000/svg"
      {...rest}
    >
      <path fill="#175DDC" d="M0 0h40v40H0z" />
      <path
        fill="#FFF"
        d="M12 9h16a1 1 0 0 1 1 1v10.5c0 5.4-4.4 9.4-9 11-4.6-1.6-9-5.6-9-11V10a1 1 0 0 1 1-1Zm8 3v16.8c3.3-1.5 6-4.4 6-8.3V12h-6Z"
      />
    </svg>
  )
}

export function AwsIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      viewBox="0 0 40 40"
      role="img"
      className={className}
      xmlns="http://www.w3.org/2000/svg"
      {...rest}
    >
      <g fill="none" fillRule="evenodd">
        <path fill="#242F3E" d="M0 0h40v40H0z" />
        <path
          fill="#FFF"
          d="M32.6982 23.9008c.361.469-.4 2.399-.741 3.263-.104.262.118.365.35.168 1.513-1.284 1.905-3.975 1.594-4.363-.307-.386-2.951-.717-4.563.432-.249.177-.206.421.069.389.908-.112 2.931-.357 3.291.111Zm-.842 2.009c.518-.378.074-.941-.454-.72-3.513 1.464-7.327 2.173-10.8 2.173-5.143 0-10.127-1.389-14.156-3.695-.352-.202-.613.155-.319.414 3.733 3.316 8.669 5.309 14.147 5.309 3.91 0 8.451-1.208 11.582-3.481ZM29.7122 20.6948c-.498 0-.985-.053-1.459-.161-.476-.109-.84-.232-1.093-.373-.155-.084-.252-.172-.291-.258a.751.751 0 0 1-.058-.26v-.469c0-.194.073-.293.216-.293.055 0 .113.013.173.033.061.023.141.055.241.098.32.141.667.248 1.044.324.376.075.751.113 1.126.113.597 0 1.058-.102 1.384-.308.327-.204.489-.495.489-.873 0-.26-.085-.475-.257-.649-.171-.174-.489-.333-.952-.485l-1.375-.421c-.697-.216-1.202-.529-1.517-.938-.315-.412-.472-.859-.472-1.347 0-.387.085-.729.258-1.027.17-.297.395-.55.676-.761.285-.21.614-.368.989-.478.374-.107.772-.162 1.192-.162.21 0 .423.014.64.041.215.026.419.062.612.105.193.045.373.093.538.146.166.055.298.109.399.162.131.075.224.151.281.227.055.075.083.177.083.308v.436c0 .195-.072.291-.217.291-.077 0-.197-.036-.364-.112-.54-.239-1.15-.356-1.821-.356-.542 0-.963.086-1.261.258-.299.174-.448.449-.448.827 0 .258.094.477.283.655.188.178.535.348 1.044.511l1.342.422c.685.214 1.174.512 1.466.888.294.379.441.81.441 1.295 0 .401-.083.76-.25 1.078-.166.319-.395.59-.689.817-.292.227-.642.399-1.051.518-.41.12-.857.178-1.342.178ZM17.5472 20.4508c-.166 0-.287-.027-.365-.087-.078-.061-.144-.181-.199-.365l-2.222-7.157c-.053-.184-.082-.307-.082-.371 0-.151.078-.227.233-.227h.927c.177 0 .301.03.374.09.071.058.134.178.189.364l1.591 6.12 1.477-6.12c.044-.186.104-.306.181-.364.077-.06.204-.09.38-.09h.765c.175 0 .302.03.38.09.077.058.138.178.182.364l1.493 6.201 1.64-6.201c.055-.186.118-.306.19-.364.073-.06.196-.09.373-.09h.878c.156 0 .233.076.233.227 0 .041-.007.091-.016.144-.013.056-.033.131-.068.227l-2.286 7.157c-.055.184-.122.304-.2.365-.077.06-.199.087-.364.087h-.813c-.176 0-.303-.03-.38-.094-.077-.065-.138-.191-.182-.373l-1.476-5.96-1.457 5.96c-.044.182-.106.308-.183.373-.078.064-.204.094-.381.094h-.812ZM9.9392 19.4488c.311 0 .636-.057.979-.17.342-.114.64-.31.894-.592.156-.172.262-.369.324-.591.06-.22.089-.487.089-.801v-.388a9.414 9.414 0 0 0-.869-.154 8.957 8.957 0 0 0-.887-.057c-.629 0-1.1.124-1.408.373-.309.248-.465.603-.465 1.07 0 .431.117.756.349.978.232.222.564.332.994.332Zm3.846-1.408c0 .345.035.619.107.825.073.206.175.428.307.664.044.076.066.146.066.209 0 .099-.061.191-.182.276l-.597.39a.502.502 0 0 1-.248.081.407.407 0 0 1-.282-.129 2.954 2.954 0 0 1-.339-.43 5.95 5.95 0 0 1-.291-.544c-.741.853-1.668 1.28-2.784 1.28-.796 0-1.426-.22-1.891-.664-.463-.442-.695-1.036-.695-1.78 0-.787.287-1.423.863-1.903.573-.48 1.348-.721 2.319-.721.321 0 .655.025 1.003.073.347.048.71.117 1.084.203v-.679c0-.702-.147-1.196-.446-1.483-.298-.286-.811-.428-1.54-.428-.333 0-.673.039-1.021.12-.347.081-.688.186-1.019.315-.155.065-.266.106-.331.122a.977.977 0 0 1-.149.024c-.132 0-.2-.096-.2-.292v-.452c0-.152.024-.26.068-.323.044-.066.132-.131.265-.195.331-.163.729-.303 1.192-.421.465-.119.956-.179 1.476-.179 1.126 0 1.952.253 2.477.753.524.502.788 1.26.788 2.275v3.013Z"
        />
      </g>
    </svg>
  )
}

export function OpenAIIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      fill="currentColor"
      width="100%"
      height="100%"
      viewBox="0 0 24 24"
      role="img"
      xmlns="http://www.w3.org/2000/svg"
      className={cn("rounded-full", className)}
      {...rest}
    >
      <path d="M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z" />
    </svg>
  )
}

export function SlackIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      enableBackground="new 0 0 2447.6 2452.5"
      viewBox="0 0 2447.6 2452.5"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      {...rest}
    >
      <g clipRule="evenodd" fillRule="evenodd">
        <path
          d="m897.4 0c-135.3.1-244.8 109.9-244.7 245.2-.1 135.3 109.5 245.1 244.8 245.2h244.8v-245.1c.1-135.3-109.5-245.1-244.9-245.3.1 0 .1 0 0 0m0 654h-652.6c-135.3.1-244.9 109.9-244.8 245.2-.2 135.3 109.4 245.1 244.7 245.3h652.7c135.3-.1 244.9-109.9 244.8-245.2.1-135.4-109.5-245.2-244.8-245.3z"
          fill="#36c5f0"
        />
        <path
          d="m2447.6 899.2c.1-135.3-109.5-245.1-244.8-245.2-135.3.1-244.9 109.9-244.8 245.2v245.3h244.8c135.3-.1 244.9-109.9 244.8-245.3zm-652.7 0v-654c.1-135.2-109.4-245-244.7-245.2-135.3.1-244.9 109.9-244.8 245.2v654c-.2 135.3 109.4 245.1 244.7 245.3 135.3-.1 244.9-109.9 244.8-245.3z"
          fill="#2eb67d"
        />
        <path
          d="m1550.1 2452.5c135.3-.1 244.9-109.9 244.8-245.2.1-135.3-109.5-245.1-244.8-245.2h-244.8v245.2c-.1 135.2 109.5 245 244.8 245.2zm0-654.1h652.7c135.3-.1 244.9-109.9 244.8-245.2.2-135.3-109.4-245.1-244.7-245.3h-652.7c-135.3.1-244.9 109.9-244.8 245.2-.1 135.4 109.4 245.2 244.7 245.3z"
          fill="#ecb22e"
        />
        <path
          d="m0 1553.2c-.1 135.3 109.5 245.1 244.8 245.2 135.3-.1 244.9-109.9 244.8-245.2v-245.2h-244.8c-135.3.1-244.9 109.9-244.8 245.2zm652.7 0v654c-.2 135.3 109.4 245.1 244.7 245.3 135.3-.1 244.9-109.9 244.8-245.2v-653.9c.2-135.3-109.4-245.1-244.7-245.3-135.4 0-244.9 109.8-244.8 245.1 0 0 0 .1 0 0"
          fill="#e01e5a"
        />
      </g>
    </svg>
  )
}

export function ServiceNowIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="94 4.5 17 17"
      className={className}
      {...rest}
    >
      <g clipRule="evenodd" fillRule="evenodd">
        <path
          d="m102.8 5.762c-4.2 0-7.5 3.3-7.5 7.5 0 2.2 0.9 4.2 2.3 5.6 0.5 0.5 1.4 0.5 2 0.1 0.8-0.7 2-1.1 3.2-1.1 1.3 0 2.3 0.4 3.2 1.1 0.6 0.5 1.4 0.4 2-0.2 1.4-1.4 2.3-3.3 2.3-5.5-0.1-4.1-3.4-7.5-7.5-7.5m-0.1 11.4c-2.3 0-3.8-1.7-3.8-3.8s1.5-3.8 3.8-3.8 3.8 1.7 3.8 3.8-1.5 3.8-3.8 3.8"
          fill="#81b5a1"
        />
      </g>
    </svg>
  )
}

export function DatadogIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      role="img"
      xmlns="http://www.w3.org/2000/svg"
      width="100%"
      height="100%"
      viewBox="0 0 800 800"
      style={{
        fillRule: "evenodd",
        clipRule: "evenodd",
        fill: "#632ca6",
      }}
      className={cn("rounded-full bg-purple-400/20", className)}
      {...rest}
    >
      <path d="m670.38 608.27-71.24-46.99-59.43 99.27-69.12-20.21-60.86 92.89 3.12 29.24 330.9-60.97-19.22-206.75-54.15 113.52zm-308.59-89.14 53.09-7.3c8.59 3.86 14.57 5.33 24.87 7.95 16.04 4.18 34.61 8.19 62.11-5.67 6.4-3.17 19.73-15.36 25.12-22.31l217.52-39.46 22.19 268.56-372.65 67.16-32.25-268.93zm404.06-96.77-21.47 4.09L703.13.27.27 81.77l86.59 702.68 82.27-11.94c-6.57-9.38-16.8-20.73-34.27-35.26-24.23-20.13-15.66-54.32-1.37-75.91 18.91-36.48 116.34-82.84 110.82-141.15-1.98-21.2-5.35-48.8-25.03-67.71-.74 7.85.59 15.41.59 15.41s-8.08-10.31-12.11-24.37c-4-5.39-7.14-7.11-11.39-14.31-3.03 8.33-2.63 17.99-2.63 17.99s-6.61-15.62-7.68-28.8c-3.92 5.9-4.91 17.11-4.91 17.11s-8.59-24.62-6.63-37.88c-3.92-11.54-15.54-34.44-12.25-86.49 21.45 15.03 68.67 11.46 87.07-15.66 6.11-8.98 10.29-33.5-3.05-81.81-8.57-30.98-29.79-77.11-38.06-94.61l-.99.71c4.36 14.1 13.35 43.66 16.8 57.99 10.44 43.47 13.24 58.6 8.34 78.64-4.17 17.42-14.17 28.82-39.52 41.56-25.35 12.78-58.99-18.32-61.12-20.04-24.63-19.62-43.68-51.63-45.81-67.18-2.21-17.02 9.81-27.24 15.87-41.16-8.67 2.48-18.34 6.88-18.34 6.88s11.54-11.94 25.77-22.27c5.89-3.9 9.35-6.38 15.56-11.54-8.99-.15-16.29.11-16.29.11s14.99-8.1 30.53-14c-11.37-.5-22.25-.08-22.25-.08s33.45-14.96 59.87-25.94c18.17-7.45 35.92-5.25 45.89 9.17 13.09 18.89 26.84 29.15 55.98 35.51 17.89-7.93 23.33-12.01 45.81-18.13 19.79-21.76 35.33-24.58 35.33-24.58s-7.71 7.07-9.77 18.18c11.22-8.84 23.52-16.22 23.52-16.22s-4.76 5.88-9.2 15.22l1.03 1.53c13.09-7.85 28.48-14.04 28.48-14.04s-4.4 5.56-9.56 12.76c9.87-.08 29.89.42 37.66 1.3 45.87 1.01 55.39-48.99 72.99-55.26 22.04-7.87 31.89-12.63 69.45 24.26 32.23 31.67 57.41 88.36 44.91 101.06-10.48 10.54-31.16-4.11-54.08-32.68-12.11-15.13-21.27-33.01-25.56-55.74-3.62-19.18-17.71-30.31-17.71-30.31S520 92.95 520 109.01c0 8.77 1.1 41.56 15.16 59.96-1.39 2.69-2.04 13.31-3.58 15.34-16.36-19.77-51.49-33.92-57.22-38.09 19.39 15.89 63.96 52.39 81.08 87.37 16.19 33.08 6.65 63.4 14.84 71.25 2.33 2.25 34.82 42.73 41.07 63.07 10.9 35.45.65 72.7-13.62 95.81l-39.85 6.21c-5.83-1.62-9.76-2.43-14.99-5.46 2.88-5.1 8.61-17.82 8.67-20.44l-2.25-3.95c-12.4 17.57-33.18 34.63-50.44 44.43-22.59 12.8-48.63 10.83-65.58 5.58-48.11-14.84-93.6-47.35-104.57-55.89 0 0-.34 6.82 1.73 8.35 12.13 13.68 39.92 38.43 66.78 55.68l-57.26 6.3 27.07 210.78c-12 1.72-13.87 2.56-27.01 4.43-11.58-40.91-33.73-67.62-57.94-83.18-21.35-13.72-50.8-16.81-78.99-11.23l-1.81 2.1c19.6-2.04 42.74.8 66.51 15.85 23.33 14.75 42.13 52.85 49.05 75.79 8.86 29.32 14.99 60.68-8.86 93.92-16.97 23.63-66.51 36.69-106.53 8.44 10.69 17.19 25.14 31.25 44.59 33.9 28.88 3.92 56.29-1.09 75.16-20.46 16.11-16.56 24.65-51.19 22.4-87.66l25.49-3.7 9.2 65.46 421.98-50.81-34.43-335.8zM509.12 244.59c-1.18 2.69-3.03 4.45-.25 13.2l.17.5.44 1.13 1.16 2.62c5.01 10.24 10.51 19.9 19.7 24.83 2.38-.4 4.84-.67 7.39-.8 8.63-.38 14.08.99 17.54 2.85.31-1.72.38-4.24.19-7.95-.67-12.97 2.57-35.03-22.36-46.64-9.41-4.37-22.61-3.02-27.01 2.43.8.1 1.52.27 2.08.46 6.65 2.33 2.14 4.62.95 7.37m69.87 121.02c-3.27-1.8-18.55-1.09-29.29.19-20.46 2.41-42.55 9.51-47.39 13.29-8.8 6.8-4.8 18.66 1.7 23.53 18.23 13.62 34.21 22.75 51.08 20.53 10.36-1.36 19.49-17.76 25.96-32.64 4.43-10.25 4.43-21.31-2.06-24.9M397.85 260.65c5.77-5.48-28.74-12.68-55.52 5.58-19.75 13.47-20.38 42.35-1.47 58.72 1.89 1.62 3.45 2.77 4.91 3.71 5.52-2.6 11.81-5.23 19.05-7.58 12.23-3.97 22.4-6.02 30.76-7.11 4-4.47 8.65-12.34 7.49-26.59-1.58-19.33-16.23-16.26-5.22-26.73" />
    </svg>
  )
}

export function UrlscanIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 950 950"
      className={cn("bg-orange-400/20", className)}
      {...rest}
    >
      <path
        d="M512 70c244 0 442 198 442 442S756 954 512 954 70 756 70 512 268 70 512 70z"
        fill="#e35946"
      />
      <path
        d="M772 730c10 9 16 22 16 37 0 29-24 53-53 53-15 0-28-6-37-16L548 655c-34 23-76 37-121 37-120 0-218-98-218-218s98-218 218-218 218 98 218 218c0 37-9 72-26 102z"
        fill="#b74837"
      />
      <path
        d="M789 721c0 29-24 53-53 53-15 0-28-6-37-16L504 564c32-18 57-46 70-80l199 200c10 9 16 22 16 37z"
        fill="#294658"
      />
      <path
        d="M428 272c86 0 156 70 156 156s-70 156-156 156-156-70-156-156 70-156 156-156z"
        fill="#26495d"
      />
      <path
        d="M428 606c-82 0-148-66-148-148s66-148 148-148 148 66 148 148-66 148-148 148z"
        fill="#3b637d"
      />
      <path
        d="M403 334c23 0 41 18 41 41s-18 41-41 41-41-18-41-41 18-41 41-41z"
        fill="#9db2c2"
      />
      <path
        d="M428 646c-120 0-218-98-218-218s98-218 218-218 218 98 218 218-98 218-218 218zm0-366c-82 0-148 66-148 148s66 148 148 148 148-66 148-148-66-148-148-148z"
        fill="#e5e9ec"
      />
    </svg>
  )
}

export function EmailrepIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width="150"
      height="100"
      viewBox="0 0 34 23"
      fill="none"
      className={className}
      {...rest}
    >
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M0.0997772 11.5L8.34994 19.6435C12.8838 24.1188 20.3157 24.1188 24.8496 19.6435L29.436 15.1163L28.5201 14.2122L27.6043 13.3082L25.7724 11.5L23.0397 8.80266L21.186 6.97293C18.6742 4.49361 14.5253 4.49361 12.0136 6.97293L11.0908 7.88375L12.9227 9.69178L13.8454 8.78111C15.3458 7.29999 17.8537 7.29999 19.3541 8.78111L19.5341 8.95872L21.2078 10.6108L22.1087 11.5L23.9405 13.3082L25.7724 15.1163L23.0179 17.8353C19.4949 21.3126 13.7045 21.3126 10.1816 17.8353L5.59527 13.3082L3.76341 11.5L1.93167 9.69178L0.0997772 11.5ZM7.42719 7.88375L9.25906 9.69178L11.0908 11.5L11.5522 11.9553L13.3839 13.7635L13.8454 14.2189C15.3458 15.7001 17.8537 15.7001 19.3541 14.2189L20.2769 13.3082L22.1087 15.1163L21.186 16.0271C18.6742 18.5064 14.5253 18.5064 12.0136 16.0271L9.72027 13.7635L7.42719 11.5L5.59527 9.69178L4.23987 8.35405L3.76341 7.88375L8.34994 3.35648C12.8838 -1.11883 20.3157 -1.11883 24.8496 3.35648L33.0998 11.5L31.2679 13.3082L29.436 11.5L27.7385 9.82443L23.0179 5.16469C19.4949 1.68739 13.7045 1.68739 10.1816 5.16469L7.42719 7.88375ZM14.7546 11.5L15.6772 12.4108C16.1666 12.8938 17.0329 12.8938 17.5224 12.4108L18.445 11.5L17.5224 10.5892C17.0329 10.1062 16.1666 10.1062 15.6772 10.5892L14.7546 11.5Z"
        fill="#00C292"
        fillOpacity="0.8"
      />
    </svg>
  )
}

export function SublimeIcon(props: IconProps) {
  return <EmailrepIcon {...props} />
}

export function WazuhIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width="100%"
      height="100%"
      viewBox="0 0 100 100"
      preserveAspectRatio="xMidYMid meet"
      className={className}
      {...rest}
    >
      <circle cx="50" cy="50" r="50" style={{ fill: "#3595f9" }} />
      <polygon
        points="51.91 56.54 44.71 33.07 39.02 33.07 31.75 56.54 24.62 33 18 33 28.51 67.27 33.84 67.27 41.83 42.5 49.82 67.27 55.15 67.27 65.66 33.07 59.11 33.07"
        style={{ fill: "#fff" }}
      />
      <circle cx="74" cy="62.5" r="4.8" style={{ fill: "#fff" }} />
    </svg>
  )
}

/** Anomali brand mark, rendered in the current text color. */
export function AnomaliIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width="100%"
      height="100%"
      viewBox="0 -3 71 71"
      preserveAspectRatio="xMidYMid meet"
      className={className}
      {...rest}
    >
      <path
        d="M23.7901 0.769531H15.9401C15.4801 0.769531 15.1401 1.18953 15.2401 1.62953C17.0401 9.35953 21.2701 18.5295 27.4001 25.6295C15.9001 22.2795 11.1601 13.2195 9.21008 6.29953C9.12008 5.98953 8.85008 5.78953 8.53008 5.78953H0.710081C0.250081 5.78953 -0.0899187 6.21953 0.0200813 6.65953C1.64008 13.5695 6.27008 25.9395 19.1801 32.1595C6.26008 38.3795 1.63008 50.7495 0.0200813 57.6595C-0.0799187 58.1095 0.250081 58.5295 0.710081 58.5295H8.54008C8.86008 58.5295 9.13008 58.3195 9.22008 58.0195C11.2601 50.7795 16.3501 41.1795 29.0801 38.2495H29.0901C22.0801 45.5095 17.2701 55.5495 15.2901 63.9395C15.1801 64.3795 15.5301 64.8095 15.9901 64.8095H23.8401C24.1601 64.8095 24.4301 64.6095 24.5101 64.3095C27.4301 54.2495 36.0501 39.0095 47.9201 37.4895C49.0101 37.3495 49.8501 36.4695 49.8501 35.3695V30.3695C49.8501 29.2695 49.0101 28.3895 47.9201 28.2495C35.9901 26.7195 27.3601 11.3395 24.4701 1.28953C24.3801 0.989531 24.1101 0.779531 23.7901 0.779531V0.769531Z"
        fill="currentColor"
      />
      <path
        d="M66.05 27.5796H59.31C57.0567 27.5796 55.23 29.4063 55.23 31.6596V34.0696C55.23 36.3229 57.0567 38.1496 59.31 38.1496H66.05C68.3033 38.1496 70.13 36.3229 70.13 34.0696V31.6596C70.13 29.4063 68.3033 27.5796 66.05 27.5796Z"
        fill="currentColor"
      />
    </svg>
  )
}

export function VirusTotalIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width="100%"
      height="100%"
      viewBox="0 0 1024 1024"
      preserveAspectRatio="xMidYMid meet"
      className={className}
      {...rest}
    >
      <circle cx="512" cy="512" r="512" style={{ fill: "#394eff" }} />
      <path
        d="M256.1 300.7 468 512.2 256.1 723.3h467.8V300.7H256.1zM678.7 678h-316l167.1-165.8L362.7 346h315.9c.1 0 .1 332 .1 332z"
        style={{ fill: "#fff" }}
      />
    </svg>
  )
}

export function PagerDutyToolIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 24 24"
      className={className}
      {...rest}
    >
      <path
        fill="#06AC38"
        d="M16.965 1.18C15.085.164 13.769 0 10.683 0H3.73v14.55h6.926c2.743 0 4.8-.164 6.61-1.37 1.975-1.303 3.004-3.484 3.004-6.007 0-2.716-1.262-4.896-3.305-5.994zm-5.5 10.326h-4.21V3.113l3.977-.027c3.62-.028 5.43 1.234 5.43 4.128 0 3.113-2.248 4.292-5.197 4.292zM3.73 17.61h3.525V24H3.73Z"
      />
    </svg>
  )
}

export function GophishToolIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width="186.667"
      height="213.333"
      viewBox="0 0 174.99999 199.99999"
      className={className}
      {...rest}
    >
      <g transform="translate(-286.786 -403.79)">
        <path
          d="M374.286 403.79l-87.5 50v100l87.5 50 87.5-50v-100l-87.5-50zm-.62 14.633l75.226 43.005v85.981l-75.226 42.99-75.225-42.99v-85.981l75.225-43.005z"
          fill="currentColor"
        />
        <path
          d="M472.126 134.444l6.911 3.808-6.753 4.081z"
          transform="matrix(.33514 0 0 .78956 188.901 398.936)"
          fill="currentColor"
          stroke="#283F50"
          strokeWidth="4"
          strokeLinecap="square"
        />
        <path
          d="M348.42 508.015v17.441-17.441z"
          fill="none"
          stroke="#283F50"
          strokeWidth="4"
        />
        <circle
          r="6.294"
          cy="456.744"
          cx="390.358"
          fill="none"
          stroke="#283F50"
          strokeWidth="4"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
        <path
          d="M390.388 527.03a20.98 20.98 0 0 1-10.49 18.17 20.98 20.98 0 0 1-20.981 0 20.98 20.98 0 0 1-10.49-18.17"
          fill="none"
          stroke="#283F50"
          strokeWidth="4"
          strokeLinecap="square"
        />
        <g stroke="#283F50">
          <path d="M390.45 463.343v61.879-61.88z" fill="none" strokeWidth="4" />
          <path
            d="M346.635 503.574l9.522 12.33-5.745-2.01-3.777-10.32z"
            fill="currentColor"
          />
        </g>
      </g>
    </svg>
  )
}

export function JiraIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      width="800px"
      height="800px"
      viewBox="0 0 32 32"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      {...rest}
    >
      <path
        d="M29.6647 15.2165L17.2075 3.1679L16 2L6.62269 11.0697L2.33526 15.2165C1.88825 15.6494 1.88825 16.3506 2.33526 16.7835L10.9025 25.0697L16 30L25.3773 20.9303L25.5225 20.7899L29.6647 16.7835C30.1118 16.3506 30.1118 15.6494 29.6647 15.2165ZM16 20.1394L11.7202 16L16 11.8606L20.2798 16L16 20.1394Z"
        fill="#2684FF"
      />
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M15.9999 11.8606C13.1979 9.15007 13.1842 4.75994 15.9694 2.0332L6.60352 11.0881L11.701 16.0184L15.9999 11.8606Z"
        fill="url(#paint0_linear_87_7658)"
      />
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M20.2912 15.9888L16 20.1392C17.3525 21.4466 18.1124 23.2202 18.1124 25.0695C18.1124 26.9189 17.3525 28.6925 16 29.9999L25.3888 20.9191L20.2912 15.9888Z"
        fill="url(#paint1_linear_87_7658)"
      />
      <defs>
        <linearGradient
          id="paint0_linear_87_7658"
          x1="15.2357"
          y1="7.67312"
          x2="8.09646"
          y2="10.7902"
          gradientUnits="userSpaceOnUse"
        >
          <stop offset="0.18" stopColor="#0052CC" />
          <stop offset="1" stopColor="#2684FF" />
        </linearGradient>
        <linearGradient
          id="paint1_linear_87_7658"
          x1="16.8177"
          y1="24.2786"
          x2="23.9441"
          y2="21.1836"
          gradientUnits="userSpaceOnUse"
        >
          <stop offset="0.18" stopColor="#0052CC" />
          <stop offset="1" stopColor="#2684FF" />
        </linearGradient>
      </defs>
    </svg>
  )
}

export function AtlassianIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      {...rest}
    >
      <title>Atlassian</title>
      <path
        d="M7.12 11.084a.683.683 0 0 0-1.16.126L.075 22.974a.703.703 0 0 0 .63 1.018h8.19a.678.678 0 0 0 .63-.39c1.767-3.65.696-9.203-2.406-12.52ZM11.434.386a15.515 15.515 0 0 0-.906 15.317l3.95 7.9a.703.703 0 0 0 .628.388h8.19a.703.703 0 0 0 .63-1.017L12.63.38a.664.664 0 0 0-1.196.006Z"
        fill="#0052CC"
      />
    </svg>
  )
}

export function OllamaIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      width="646"
      height="854"
      viewBox="0 0 646 854"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={cn("rounded-full bg-sky-400/20", className)}
      {...rest}
    >
      <path
        d="M140.629 0.239929C132.66 1.52725 123.097 5.69568 116.354 10.845C95.941 26.3541 80.1253 59.2728 73.4435 100.283C70.9302 115.792 69.2138 137.309 69.2138 153.738C69.2138 173.109 71.4819 197.874 74.7309 214.977C75.4665 218.778 75.8343 222.15 75.5278 222.395C75.2826 222.64 72.2788 225.092 68.9072 227.789C57.3827 236.984 44.2029 251.145 35.1304 264.08C17.7209 288.784 6.44151 316.86 1.72133 347.265C-0.117698 359.28 -0.608106 383.555 0.863118 395.57C4.11207 423.278 12.449 446.695 26.7321 468.151L31.391 475.078L30.0424 477.346C20.4794 493.407 12.3264 516.64 8.52575 538.953C5.522 556.608 5.15419 561.328 5.15419 584.99C5.15419 608.837 5.4607 613.557 8.28054 630.047C11.6521 649.786 18.5178 670.689 26.1804 684.605C28.6938 689.141 34.8239 698.581 35.5595 699.072C35.8047 699.194 35.0691 701.462 33.9044 704.098C25.077 723.408 17.537 749.093 14.4106 770.733C12.2038 785.567 11.8973 790.349 11.8973 805.981C11.8973 825.903 13.0007 835.589 17.1692 851.466L17.7822 853.795H44.019H70.3172L68.6007 850.546C57.9957 830.93 57.0149 794.517 66.1487 758.166C70.3172 741.369 75.0374 729.048 83.8647 712.067L89.1366 701.769V695.455C89.1366 689.57 89.014 688.896 87.1137 685.034C85.6424 682.091 83.6808 679.578 80.1866 676.145C74.2404 670.383 69.9494 664.314 66.5165 656.835C51.4365 624.1 48.494 575.489 59.0991 534.049C63.5128 516.762 70.8076 501.376 78.4702 492.978C83.6808 487.215 86.378 480.779 86.378 474.097C86.378 467.17 83.926 461.469 78.4089 455.523C62.5932 438.604 52.8464 418.006 49.3522 394.038C44.3868 359.893 53.3981 322.683 73.8726 293.198C93.9181 264.263 122.055 245.689 153.503 240.724C160.552 239.559 173.732 239.743 181.088 241.092C189.119 242.502 194.145 242.072 199.295 239.62C205.67 236.617 208.858 232.877 212.597 224.295C215.907 216.633 218.482 212.464 225.409 203.821C233.746 193.461 241.776 186.411 254.649 177.89C269.362 168.266 286.097 161.278 302.771 157.906C308.839 156.68 311.659 156.496 323 156.496C334.341 156.496 337.161 156.68 343.229 157.906C367.688 162.872 391.964 175.5 411.335 193.399C415.503 197.261 425.495 209.644 428.683 214.794C429.909 216.816 432.055 221.108 433.403 224.295C437.142 232.877 440.33 236.617 446.705 239.62C451.671 242.011 456.881 242.502 464.605 241.214C476.804 239.13 486.183 239.314 498.137 241.766C538.841 249.98 574.273 283.512 589.966 328.446C603.636 367.862 599.774 409.118 579.422 440.626C575.989 445.96 572.556 450.251 567.591 455.523C556.863 466.986 556.863 481.208 567.53 492.978C585.062 512.165 596.035 559.367 592.724 600.99C590.518 628.453 583.468 653.035 573.782 666.95C572.066 669.402 568.511 673.57 565.813 676.145C562.319 679.578 560.358 682.091 558.886 685.034C556.986 688.896 556.863 689.57 556.863 695.455V701.769L562.135 712.067C570.963 729.048 575.683 741.369 579.851 758.166C588.863 794.027 588.066 829.704 577.767 849.995C576.909 851.711 576.173 853.305 576.173 853.489C576.173 853.673 587.882 853.795 602.226 853.795H628.218L628.892 851.159C629.26 849.75 629.873 847.604 630.179 846.378C630.854 843.681 632.202 835.712 633.306 828.049C634.348 820.325 634.348 791.881 633.306 783.299C629.383 752.158 622.823 727.454 612.096 704.098C610.931 701.462 610.195 699.194 610.44 699.072C610.747 698.888 612.463 696.436 614.302 693.677C627.666 673.448 635.88 648.008 640.049 614.415C641.152 605.158 641.152 565.374 640.049 556.485C637.106 533.559 633.551 517.988 627.666 502.234C625.214 495.675 618.716 481.821 615.958 477.346L614.609 475.078L619.268 468.151C633.551 446.695 641.888 423.278 645.137 395.57C646.608 383.555 646.118 359.28 644.279 347.265C639.497 316.798 628.279 288.845 610.87 264.08C601.797 251.145 588.617 236.984 577.093 227.789C573.721 225.092 570.717 222.64 570.472 222.395C570.166 222.15 570.534 218.778 571.269 214.977C578.687 176.296 578.441 128.053 570.656 90.3524C563.913 57.4951 551.653 31.3808 535.837 16.3008C523.209 4.28578 510.336 -0.863507 494.888 0.11731C459.456 2.20154 430.89 42.9667 419.61 107.21C417.771 117.57 416.178 129.708 416.178 133.018C416.178 134.305 415.932 135.347 415.626 135.347C415.319 135.347 412.929 134.121 410.354 132.589C383.014 116.405 352.608 107.762 323 107.762C293.392 107.762 262.986 116.405 235.646 132.589C233.071 134.121 230.681 135.347 230.374 135.347C230.068 135.347 229.822 134.305 229.822 133.018C229.822 129.585 228.167 117.08 226.39 107.21C216.152 49.5259 192.674 11.3354 161.472 1.71112C157.181 0.423799 144.982 -0.434382 140.629 0.239929ZM151.051 50.139C159.878 57.1273 169.686 77.1114 175.326 99.4863C176.368 103.532 177.471 108.191 177.778 109.907C178.023 111.563 178.697 115.302 179.249 118.183C181.64 131.179 182.743 145.217 182.866 162.32L182.927 179.178L178.697 185.43L174.468 191.744H164.598C153.074 191.744 141.61 193.216 130.637 196.158C126.714 197.139 122.913 198.12 122.178 198.304C121.013 198.549 120.829 198.181 120.155 193.154C116.538 165.875 116.722 135.654 120.707 110.52C125.12 82.5059 135.419 57.1273 145.472 49.6486C147.863 47.8708 148.292 47.9321 151.051 50.139ZM500.589 49.7098C506.658 54.1848 513.34 66.0772 518.305 81.2798C528.297 111.685 531.117 153.431 525.845 193.154C525.171 198.181 524.987 198.549 523.822 198.304C523.087 198.12 519.286 197.139 515.363 196.158C504.39 193.216 492.926 191.744 481.402 191.744H471.532L467.303 185.43L463.073 179.178L463.134 162.32C463.257 138.535 465.464 119.961 470.735 99.3024C476.314 77.1114 486.183 57.1273 494.949 50.139C497.708 47.9321 498.137 47.8708 500.589 49.7098Z"
        fill="currentColor"
      />
      <path
        d="M313.498 358.237C300.195 359.525 296.579 360.015 290.203 361.303C279.843 363.448 265.989 368.23 256.365 372.95C222.895 389.317 199.846 416.596 192.796 448.166C191.386 454.419 191.202 456.503 191.202 467.047C191.202 477.468 191.386 479.736 192.735 485.682C202.114 526.938 240.12 557.405 289.284 562.983C299.95 564.148 346.049 564.148 356.715 562.983C396.193 558.508 430.154 537.114 445.418 507.076C449.463 499.046 451.425 493.835 453.264 485.682C454.613 479.736 454.797 477.468 454.797 467.047C454.797 456.503 454.613 454.419 453.203 448.166C442.965 402.313 398.461 366.207 343.903 359.341C336.792 358.483 318.157 357.747 313.498 358.237ZM336.424 391.585C354.631 393.547 372.96 400.045 387.672 409.853C395.58 415.125 406.737 426.159 411.518 433.393C417.403 442.342 420.774 451.476 422.307 462.572C422.981 467.66 422.614 471.522 420.774 479.736C417.893 491.996 408.943 504.808 396.867 513.758C391.227 517.865 379.519 523.812 372.347 526.141C358.738 530.493 349.849 531.29 318.095 531.045C297.376 530.861 293.697 530.677 287.751 529.574C267.461 525.773 251.4 517.681 239.753 505.36C230.312 495.429 226.021 486.357 223.692 471.706C222.65 464.901 224.611 453.622 228.596 444.12C233.439 432.534 245.944 418.129 258.327 409.853C272.671 400.29 291.552 393.486 308.9 391.647C315.582 390.911 329.742 390.911 336.424 391.585Z"
        fill="currentColor"
      />
      <path
        d="M299.584 436.336C294.925 438.849 291.676 445.224 292.657 449.944C293.76 455.032 298.235 460.182 305.223 464.412C308.963 466.68 309.208 466.986 309.392 469.254C309.514 470.603 309.024 474.465 308.35 477.898C307.614 481.269 307.062 484.825 307.062 485.806C307.124 488.442 309.576 492.733 312.15 494.817C314.419 496.656 314.848 496.717 321.223 496.901C327.047 497.085 328.273 496.962 330.602 495.859C336.61 492.916 338.142 487.522 335.935 477.162C334.096 468.519 334.464 467.17 339.062 464.534C343.904 461.714 349.054 456.749 350.586 453.377C353.529 446.941 350.831 439.646 344.333 436.274C342.74 435.477 340.778 435.11 337.897 435.11C333.422 435.11 330.541 436.152 325.269 439.523L322.265 441.424L320.365 440.259C312.58 435.661 311.17 435.11 306.449 435.171C303.078 435.171 301.239 435.477 299.584 436.336Z"
        fill="currentColor"
      />
      <path
        d="M150.744 365.165C139.894 368.598 131.802 376.567 127.634 387.908C125.611 393.303 124.63 401.824 125.488 406.421C127.511 417.394 136.522 427.386 146.76 430.145C159.633 433.516 169.257 431.309 177.778 422.85C182.743 418.007 185.441 413.777 188.138 406.911C190.099 402.069 190.222 401.211 190.222 394.345L190.283 386.989L187.709 381.717C183.601 373.38 176.184 367.188 167.602 364.92C162.759 363.694 154.974 363.756 150.744 365.165Z"
        fill="currentColor"
      />
      <path
        d="M478.153 364.982C469.755 367.25 462.276 373.502 458.291 381.717L455.717 386.989L455.778 394.345C455.778 401.211 455.901 402.069 457.862 406.911C460.56 413.777 463.257 418.007 468.222 422.85C476.743 431.309 486.367 433.516 499.241 430.145C506.658 428.183 514.075 421.93 517.631 414.635C520.696 408.444 521.431 403.969 520.451 396.919C518.183 380.797 508.742 369.089 494.704 364.982C490.597 363.756 482.628 363.756 478.153 364.982Z"
        fill="currentColor"
      />
    </svg>
  )
}

export function VllmIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      viewBox="0 0 96 96"
      role="img"
      aria-label="vLLM"
      className={className}
      xmlns="http://www.w3.org/2000/svg"
      {...rest}
    >
      <path
        fill="#fdb515"
        d="m41.0477 27.293962l0 55.30709l-27.653542 -55.30709z"
        fillRule="evenodd"
      />
      <path
        fill="#30a2ff"
        d="m41.046566 82.60105l21.72966 0l18.653545 -70.385826l-25.574806 13.461943z"
        fillRule="evenodd"
      />
    </svg>
  )
}

export function OpenRouterIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      viewBox="0 0 401.4 293.7"
      role="img"
      aria-label="OpenRouter"
      className={className}
      xmlns="http://www.w3.org/2000/svg"
      {...rest}
    >
      <path
        fill="#7624F4"
        d="M303.9475,17.19926c42.79734,0,77.48933,34.69327,77.48933,77.48933s-34.69199,77.48933-77.48933,77.48933l76.86166,76.86244c9.76367,9.76313,2.84903,26.45667-10.95697,26.45667h-220.88335c-71.32686,0-129.14889-57.82202-129.14889-129.14889S77.64197,17.19926,148.96884,17.19926h154.97866ZM148.96884,68.85881c-42.79607,0-77.48933,34.69327-77.48933,77.48933s34.69327,77.48933,77.48933,77.48933,77.48933-34.69327,77.48933-77.48933-34.69327-77.48933-77.48933-77.48933Z"
      />
    </svg>
  )
}

/**
 * LiteLLM brand mark. LiteLLM publishes raster assets only, so this renders
 * the official favicon shipped in `public/`.
 */
export function LiteLLMIcon({ className }: { className?: string }) {
  return <img src="/litellm-icon.png" alt="LiteLLM" className={className} />
}

export function GoogleSheetsIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 47.333 65.083"
      width="100%"
      height="100%"
      className={className}
      {...rest}
    >
      <defs>
        <linearGradient
          id="sheets-gradient"
          x1="50.0053945%"
          y1="8.58610612%"
          x2="50.0053945%"
          y2="100.013939%"
        >
          <stop stopColor="#263238" stopOpacity="0.2" offset="0%" />
          <stop stopColor="#263238" stopOpacity="0.02" offset="100%" />
        </linearGradient>
        <radialGradient
          id="sheets-radial"
          cx="3.16804688%"
          cy="2.71744318%"
          fx="3.16804688%"
          fy="2.71744318%"
          r="161.248516%"
          gradientTransform="translate(0.031680,0.027174),scale(1.000000,0.727273),translate(-0.031680,-0.027174)"
        >
          <stop stopColor="#FFFFFF" stopOpacity="0.1" offset="0%" />
          <stop stopColor="#FFFFFF" stopOpacity="0" offset="100%" />
        </radialGradient>
      </defs>
      <path
        d="M29.583 0L4.438 0C1.997 0 0 1.997 0 4.438v56.208c0 2.441 1.997 4.438 4.438 4.438h38.458c2.441 0 4.438-1.997 4.438-4.438V17.75L29.583 0z"
        fill="#0F9D58"
      />
      <path
        d="M11.833 31.802v21.448h23.667V31.802H11.833zm10.354 18.49h-7.396v-3.698h7.396v3.698zm0-5.917h-7.396v-3.698h7.396v3.698zm0-5.917h-7.396v-3.698h7.396v3.698zm10.354 18.49h-7.396v-3.698h7.396v3.698zm0-5.917h-7.396v-3.698h7.396v3.698zm0-5.917h-7.396v-3.698h7.396v3.698z"
        fill="#F1F1F1"
      />
      <polygon
        points="30.881 16.452 47.333 32.9 47.333 17.75"
        fill="url(#sheets-gradient)"
      />
      <path d="M29.583 0L36.979 10.354 47.333 17.75 29.583 0z" fill="#87CEAC" />
      <path
        d="M29.583 0L4.438 0C1.997 0 0 1.997 0 4.438v56.208c0 2.441 1.997 4.438 4.438 4.438h38.458c2.441 0 4.438-1.997 4.438-4.438V17.75L29.583 0z"
        fill="url(#sheets-radial)"
      />
    </svg>
  )
}

export function GoogleDocsIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 47 65"
      width="100%"
      height="100%"
      className={className}
      {...rest}
    >
      <defs>
        <linearGradient
          id="docs-gradient"
          x1="50.0053945%"
          y1="8.58610612%"
          x2="50.0053945%"
          y2="100.013939%"
        >
          <stop stopColor="#1A237E" stopOpacity="0.2" offset="0%" />
          <stop stopColor="#1A237E" stopOpacity="0.02" offset="100%" />
        </linearGradient>
        <radialGradient
          id="docs-radial"
          cx="3.16804688%"
          cy="2.71744318%"
          fx="3.16804688%"
          fy="2.71744318%"
          r="161.248516%"
          gradientTransform="translate(0.031680,0.027174),scale(1.000000,0.723077),translate(-0.031680,-0.027174)"
        >
          <stop stopColor="#FFFFFF" stopOpacity="0.1" offset="0%" />
          <stop stopColor="#FFFFFF" stopOpacity="0" offset="100%" />
        </radialGradient>
      </defs>
      <path
        d="M29.375 0L4.406 0C1.983 0 0 1.994 0 4.432v56.136c0 2.438 1.983 4.432 4.406 4.432h38.188c2.423 0 4.406-1.994 4.406-4.432V17.727L29.375 0z"
        fill="#4285F4"
      />
      <polygon
        points="30.664 16.431 47 32.858 47 17.727"
        fill="url(#docs-gradient)"
      />
      <path
        d="M11.75 47.273h23.5v-2.955H11.75v2.955zm0 5.909h17.625v-2.955H11.75v2.955zm0-20.682v2.955h23.5V32.5H11.75zm0 8.864h23.5v-2.955H11.75v2.955z"
        fill="#F1F1F1"
      />
      <path d="M29.375 0L36.719 10.341 47 17.727 29.375 0z" fill="#A1C2FA" />
      <path
        d="M29.375 0L4.406 0C1.983 0 0 1.994 0 4.432v56.136c0 2.438 1.983 4.432 4.406 4.432h38.188c2.423 0 4.406-1.994 4.406-4.432V17.727L29.375 0z"
        fill="url(#docs-radial)"
      />
    </svg>
  )
}

export function GoogleSlidesIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 47 65"
      width="100%"
      height="100%"
      className={className}
      {...rest}
    >
      <path
        d="M29.375 0L4.406 0C1.983 0 0 1.994 0 4.432v56.136c0 2.438 1.983 4.432 4.406 4.432h38.188c2.423 0 4.406-1.994 4.406-4.432V17.727L29.375 0z"
        fill="#F4B400"
      />
      <path
        d="M29.375 0v13.295c0 2.448 1.983 4.432 4.406 4.432H47L29.375 0z"
        fill="#F1A800"
      />
      <path
        d="M11.75 29.545h23.5c1.22 0 2.203.99 2.203 2.216v13.296c0 1.226-.983 2.216-2.203 2.216h-23.5c-1.22 0-2.203-.99-2.203-2.216V31.761c0-1.226.983-2.216 2.203-2.216zm2.203 4.432v8.864h19.094v-8.864H13.953z"
        fill="#F1F1F1"
      />
    </svg>
  )
}

/** Official Google Vault product mark. */
export function GoogleVaultIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 192 192"
      width="100%"
      height="100%"
      className={className}
      {...rest}
    >
      <title>Google Vault</title>
      <path
        d="M132.32,96.3l12.43-9.42l10.99-14.01c-3.48-8.8-12.6-25.05-12.6-25.05s-15.95-8.1-23.69-11.14 l-14.18,10.08l-9.15,13.08l-9.16-13.26l-14-10.07c-7.81,3-23.88,12.09-23.88,12.09s-9.31,15.37-12.83,24.27l11.01,14.03 l12.27,9.26l-13.03,9.93l-10.49,13.42c3.1,8.08,11.67,23.5,11.67,23.5s16.05,9.8,24.68,13.22l13.19-10.17L96,132.62l9.27,12.29 l14.35,11.33c8.08-3.19,23.44-11.96,23.44-11.96s9.43-15.86,12.75-24.33l-10.79-13.9L132.32,96.3z M96.01,122.59 c-14.41,0-26.1-11.68-26.1-26.1c0-14.41,11.68-26.1,26.1-26.1s26.1,11.68,26.1,26.1C122.11,110.91,110.42,122.59,96.01,122.59z"
        fill="#1967D2"
      />
      <path
        d="M132.32,96.3l23.43-23.43c2.9,7.31,4.5,15.28,4.5,23.62c0,8.28-1.58,16.19-4.44,23.46L132.32,96.3z M36.26,72.88c-2.89,7.31-4.5,15.27-4.5,23.61c0,8.12,1.52,15.87,4.27,23.02l23.51-23.35L36.26,72.88z M119.46,36.68 c-7.27-2.85-15.17-4.43-23.45-4.43c-8.12,0-15.88,1.52-23.04,4.27l23.16,23.32L119.46,36.68z M72.39,156.23 c7.31,2.9,15.28,4.5,23.62,4.5c8.34,0,16.3-1.61,23.61-4.5L96,132.62L72.39,156.23z M155.81,119.95 c-6.5,16.55-19.66,29.74-36.19,36.28l22.91,22.91c3.14,3.14,8.22,3.14,11.36,0l24.8-24.8c3.13-3.13,3.14-8.2,0.02-11.34 L155.81,119.95z M155.75,72.87l23.4-23.4c3.14-3.14,3.14-8.22,0-11.36l-24.8-24.8c-3.13-3.13-8.2-3.14-11.34-0.02l-23.56,23.39 C136.01,43.18,149.21,56.34,155.75,72.87z M36.03,119.51l-23.16,23c-3.16,3.13-3.16,8.23-0.02,11.38l25.26,25.26 c3.14,3.14,8.22,3.14,11.36,0l22.92-22.92C55.71,149.63,42.47,136.27,36.03,119.51z M72.97,36.52L49.49,12.87 c-3.13-3.16-8.23-3.16-11.38-0.02L12.85,38.11c-3.14,3.14-3.14,8.22,0,11.36l23.41,23.41C42.86,56.21,56.22,42.96,72.97,36.52z"
        fill="#4285F4"
      />
    </svg>
  )
}

export function GoogleFormsIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 47 65"
      width="100%"
      height="100%"
      className={className}
      {...rest}
    >
      <path
        d="M29.375 0L4.406 0C1.983 0 0 1.994 0 4.432v56.136c0 2.438 1.983 4.432 4.406 4.432h38.188c2.423 0 4.406-1.994 4.406-4.432V17.727L29.375 0z"
        fill="#7248B9"
      />
      <path
        d="M29.375 0v13.295c0 2.448 1.983 4.432 4.406 4.432H47L29.375 0z"
        fill="#56368A"
      />
      <g fill="#F1F1F1">
        <circle cx="14.688" cy="31.761" r="2.216" />
        <rect x="20.563" y="30.284" width="16.156" height="2.955" rx="1.477" />
        <circle cx="14.688" cy="40.625" r="2.216" />
        <rect x="20.563" y="39.148" width="16.156" height="2.955" rx="1.477" />
        <circle cx="14.688" cy="49.489" r="2.216" />
        <rect x="20.563" y="48.011" width="16.156" height="2.955" rx="1.477" />
      </g>
    </svg>
  )
}

export function GoogleDriveIcon(props: React.SVGProps<SVGSVGElement>) {
  return (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 87.3 78" {...props}>
      <path
        fill="#0066da"
        d="m6.6 66.85 3.85 6.65c.8 1.4 1.95 2.5 3.3 3.3l13.75-23.8h-27.5c0 1.55.4 3.1 1.2 4.5z"
      />
      <path
        fill="#00ac47"
        d="m43.65 25-13.75-23.8c-1.35.8-2.5 1.9-3.3 3.3l-25.4 44a9.06 9.06 0 0 0-1.2 4.5h27.5z"
      />
      <path
        fill="#ea4335"
        d="m73.55 76.8c1.35-.8 2.5-1.9 3.3-3.3l1.6-2.75 7.65-13.25c.8-1.4 1.2-2.95 1.2-4.5h-27.502l5.852 11.5z"
      />
      <path
        fill="#00832d"
        d="m43.65 25 13.75-23.8c-1.35-.8-2.9-1.2-4.5-1.2h-18.5c-1.6 0-3.15.45-4.5 1.2z"
      />
      <path
        fill="#2684fc"
        d="m59.8 53h-32.3l-13.75 23.8c1.35.8 2.9 1.2 4.5 1.2h50.8c1.6 0 3.15-.45 4.5-1.2z"
      />
      <path
        fill="#ffba00"
        d="m73.4 26.5-12.7-22c-.8-1.4-1.95-2.5-3.3-3.3l-13.75 23.8 16.15 28h27.45c0-1.55-.4-3.1-1.2-4.5z"
      />
    </svg>
  )
}

export function GmailIcon(props: React.SVGProps<SVGSVGElement>) {
  return (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" {...props}>
      <path
        fill="#4caf50"
        d="M45,16.2l-5,2.75l-5,4.75L35,40h7c1.657,0,3-1.343,3-3V16.2z"
      />
      <path
        fill="#1e88e5"
        d="M3,16.2l3.614,1.71L13,23.7V40H6c-1.657,0-3-1.343-3-3V16.2z"
      />
      <polygon
        fill="#e53935"
        points="35,11.2 24,19.45 13,11.2 12,17 13,23.7 24,31.95 35,23.7 36,17"
      />
      <path
        fill="#c62828"
        d="M3,12.298V16.2l10,7.5V11.2L9.876,8.859C9.132,8.301,8.228,8,7.298,8h0C4.924,8,3,9.924,3,12.298z"
      />
      <path
        fill="#fbc02d"
        d="M45,12.298V16.2l-10,7.5V11.2l3.124-2.341C38.868,8.301,39.772,8,40.702,8h0 C43.076,8,45,9.924,45,12.298z"
      />
    </svg>
  )
}

export function MicrosoftIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      viewBox="0 0 256 256"
      xmlns="http://www.w3.org/2000/svg"
      preserveAspectRatio="xMidYMid"
      className={className}
      {...rest}
    >
      <path fill="#F1511B" d="M121.666 121.666H0V0h121.666z" />
      <path fill="#80CC28" d="M256 121.666H134.335V0H256z" />
      <path fill="#00ADEF" d="M121.663 256.002H0V134.336h121.663z" />
      <path fill="#FBBC09" d="M256 256.002H134.335V134.336H256z" />
    </svg>
  )
}

/**
 * Official Vercel logomark.
 * https://vercel.com/geist/brands
 */
export function VercelIcon({ className, ...rest }: IconProps) {
  return (
    <svg viewBox="0 0 76 65" className={className} {...rest}>
      <path d="M37.5274 0L75.0548 65H0L37.5274 0Z" fill="currentColor" />
    </svg>
  )
}

export function GitHubIcon({ className, ...rest }: IconProps) {
  return (
    <svg viewBox="0 0 438.549 438.549" className={className} {...rest}>
      <path
        fill="currentColor"
        d="M409.132 114.573c-19.608-33.596-46.205-60.194-79.798-79.8-33.598-19.607-70.277-29.408-110.063-29.408-39.781 0-76.472 9.804-110.063 29.408-33.596 19.605-60.192 46.204-79.8 79.8C9.803 148.168 0 184.854 0 224.63c0 47.78 13.94 90.745 41.827 128.906 27.884 38.164 63.906 64.572 108.063 79.227 5.14.954 8.945.283 11.419-1.996 2.475-2.282 3.711-5.14 3.711-8.562 0-.571-.049-5.708-.144-15.417a2549.81 2549.81 0 01-.144-25.406l-6.567 1.136c-4.187.767-9.469 1.092-15.846 1-6.374-.089-12.991-.757-19.842-1.999-6.854-1.231-13.229-4.086-19.13-8.559-5.898-4.473-10.085-10.328-12.56-17.556l-2.855-6.57c-1.903-4.374-4.899-9.233-8.992-14.559-4.093-5.331-8.232-8.945-12.419-10.848l-1.999-1.431c-1.332-.951-2.568-2.098-3.711-3.429-1.142-1.331-1.997-2.663-2.568-3.997-.572-1.335-.098-2.43 1.427-3.289 1.525-.859 4.281-1.276 8.28-1.276l5.708.853c3.807.763 8.516 3.042 14.133 6.851 5.614 3.806 10.229 8.754 13.846 14.842 4.38 7.806 9.657 13.754 15.846 17.847 6.184 4.093 12.419 6.136 18.699 6.136 6.28 0 11.704-.476 16.274-1.423 4.565-.952 8.848-2.383 12.847-4.285 1.713-12.758 6.377-22.559 13.988-29.41-10.848-1.14-20.601-2.857-29.264-5.14-8.658-2.286-17.605-5.996-26.835-11.14-9.235-5.137-16.896-11.516-22.985-19.126-6.09-7.614-11.088-17.61-14.987-29.979-3.901-12.374-5.852-26.648-5.852-42.826 0-23.035 7.52-42.637 22.557-58.817-7.044-17.318-6.379-36.732 1.997-58.24 5.52-1.715 13.706-.428 24.554 3.853 10.85 4.283 18.794 7.952 23.84 10.994 5.046 3.041 9.089 5.618 12.135 7.708 17.705-4.947 35.976-7.421 54.818-7.421s37.117 2.474 54.823 7.421l10.849-6.849c7.419-4.57 16.18-8.758 26.262-12.565 10.088-3.805 17.802-4.853 23.134-3.138 8.562 21.509 9.325 40.922 2.279 58.24 15.036 16.18 22.559 35.787 22.559 58.817 0 16.178-1.958 30.497-5.853 42.966-3.9 12.471-8.941 22.457-15.125 29.979-6.191 7.521-13.901 13.85-23.131 18.986-9.232 5.14-18.182 8.85-26.84 11.136-8.662 2.286-18.415 4.004-29.263 5.146 9.894 8.562 14.842 22.077 14.842 40.539v60.237c0 3.422 1.19 6.279 3.572 8.562 2.379 2.279 6.136 2.95 11.276 1.995 44.163-14.653 80.185-41.062 108.068-79.226 27.88-38.161 41.825-81.126 41.825-128.906-.01-39.771-9.818-76.454-29.414-110.049z"
      ></path>
    </svg>
  )
}

export function GoogleIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 24 24"
      className={className}
      {...rest}
    >
      <path
        d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z"
        fill="#4285F4"
      />
      <path
        d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z"
        fill="#34A853"
      />
      <path
        d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.07H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.93l2.85-2.22.81-.62z"
        fill="#FBBC05"
      />
      <path
        d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.07l3.66 2.84c.87-2.6 3.3-4.53 6.16-4.53z"
        fill="#EA4335"
      />
      <path d="M1 1h22v22H1z" fill="none" />
    </svg>
  )
}

/**
 * Google Cloud Logging product mark.
 *
 * Source: Google's official Cloud product icon library, `cloud_logging.svg`
 * from the legacy icon pack linked at https://cloud.google.com/icons. The
 * vector geometry and official colors are preserved; CSS classes from the
 * source SVG are expressed as presentation attributes for React.
 */
export function GoogleCloudLoggingIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 24 24"
      aria-hidden="true"
      className={className}
      {...rest}
    >
      <rect fill="#4285f4" x="6" y="11" width="4" height="2" />
      <rect fill="#4285f4" x="4" y="18" width="6" height="2" />
      <polygon fill="#4285f4" points="4 18 6 18 6 6 4 6 4 18" />
      <polygon fill="#669df6" points="9 7 22 7 22 3 9 3 9 7" />
      <polygon fill="#669df6" points="9 14 22 14 22 10 9 10 9 14" />
      <polygon fill="#669df6" points="9 21 22 21 22 17 9 17 9 21" />
      <polygon fill="#aecbfa" points="2 8 8 8 8 2 2 2 2 8" />
    </svg>
  )
}

export function MicrosoftDefenderIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width="48"
      height="48"
      viewBox="0 0 48 48"
      className={className}
      {...rest}
    >
      <path fill="#0370c8" d="M24 44a1 1 0 0 1 0-2v2z" />
      <path fill="#0f5094" d="M25 43a1 1 0 0 1-1 1v-2a1 1 0 0 1 1 1z" />
      <circle cx="42" cy="11" r="1" fill="#0883d9" />
      <circle cx="6" cy="11" r="1" fill="#33bff0" />
      <path fill="#0f5094" d="m24 43 .427.907s15.144-7.9 18.08-19.907H24v19z" />
      <path
        fill="#0883d9"
        d="m43 11-1-1c-11.122 0-11.278-6-18-6v20h18.507c.315-1.288.493-2.622.493-4v-9z"
      />
      <path fill="#0370c8" d="m24 43-.427.907S8.429 36.007 5.493 24H24v19z" />
      <path
        fill="#33bff0"
        d="m5 11 1-1c11.122 0 11.278-6 18-6v20H5.493A16.789 16.789 0 0 1 5 20v-9z"
      />
    </svg>
  )
}
export function MicrosoftEntraIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width="18"
      height="18"
      data-name="Layer 1"
      className={className}
      {...rest}
    >
      <path
        fill="#225086"
        d="M3.802 14.032c.388.242 1.033.511 1.715.511.621 0 1.198-.18 1.676-.487l.002-.001L9 12.927V17a1.56 1.56 0 0 1-.824-.234l-4.374-2.734Z"
      />
      <path
        fill="#6df"
        d="m7.853 1.507-7.5 8.46c-.579.654-.428 1.642.323 2.111l3.126 1.954c.388.242 1.033.511 1.715.511.621 0 1.198-.18 1.676-.487l.002-.001L9 12.927l-4.364-2.728 4.365-4.924V1c-.424 0-.847.169-1.147.507Z"
      />
      <path
        fill="#cbf8ff"
        d="m4.636 10.199.052.032L9 12.927h.001V5.276L9 5.275l-4.364 4.924z"
      />
      <path
        fill="#074793"
        d="M17.324 12.078c.751-.469.902-1.457.323-2.111l-4.921-5.551a3.102 3.102 0 0 0-1.313-.291c-.925 0-1.752.399-2.302 1.026l-.109.123 4.364 4.924-4.365 2.728v4.073c.287 0 .573-.078.823-.234l7.5-4.688Z"
      />
      <path
        fill="#0294e4"
        d="M9.001 1v4.275l.109-.123a3.053 3.053 0 0 1 2.302-1.026c.472 0 .916.107 1.313.291l-2.579-2.909A1.524 1.524 0 0 0 9 1.001Z"
      />
      <path fill="#96bcc2" d="M13.365 10.199 9.001 5.276v7.65l4.364-2.727z" />
    </svg>
  )
}

/**
 * Stable ids for SVG fragments (clip paths, gradients) referenced by `url(#…)`.
 *
 * This module is imported by server components (for example
 * `src/app/status/page.tsx`), so `useId()` is not available here. Namespacing
 * each fragment per icon keeps one brand mark from hijacking another's
 * gradient or clip path when several icons render on the same page. Repeat
 * instances of the *same* icon re-declare an identical definition, which
 * resolves to identical output.
 */
const MICROSOFT_GRAPH_CLIP_ID = "tracecat-microsoft-graph-clip"
const MICROSOFT_OUTLOOK_GRADIENT_ID = "tracecat-microsoft-outlook-gradient"
const MICROSOFT_INTUNE_SCREEN_GRADIENT_ID = "tracecat-microsoft-intune-screen"
const MICROSOFT_INTUNE_STAND_GRADIENT_ID = "tracecat-microsoft-intune-stand"
const MICROSOFT_INTUNE_USER_GRADIENT_ID = "tracecat-microsoft-intune-user"

/**
 * Microsoft Graph product mark, also used for Microsoft Graph Security.
 *
 * Source: Microsoft's official `microsoft-graph.svg` docs asset,
 * https://github.com/MicrosoftDocs/m365copilot-docs/blob/main/docs/assets/icons/microsoft-graph.svg
 * (raw: https://raw.githubusercontent.com/MicrosoftDocs/m365copilot-docs/main/docs/assets/icons/microsoft-graph.svg).
 * The clip path, polygon points, fill colors, and `0 0 48 48` viewBox are
 * copied verbatim; only the source's `<style>` block and its `<use>`-indirected
 * clip path were rewritten as presentation attributes and a direct
 * `<clipPath>`. Microsoft publishes no separate Graph Security product mark,
 * so the Graph mark stands in for it. Provenance note only — not an
 * endorsement by Microsoft.
 */
export function MicrosoftGraphIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 48 48"
      aria-hidden="true"
      className={className}
      {...rest}
    >
      <defs>
        <clipPath id={MICROSOFT_GRAPH_CLIP_ID}>
          <path d="M34.9,3.2H13.1c-0.7,0-1.4,0.4-1.8,1L0.5,23c-0.4,0.6-0.4,1.4,0,2.1l10.9,18.7c0.4,0.6,1.1,1,1.8,1h21.7c0.7,0,1.4-0.4,1.8-1L47.5,25c0.4-0.6,0.4-1.4,0-2.1L36.7,4.3C36.3,3.6,35.6,3.2,34.9,3.2z" />
        </clipPath>
      </defs>
      <g clipPath={`url(#${MICROSOFT_GRAPH_CLIP_ID})`}>
        <polygon fill="#28A8EA" points="11.3,3.1 15.6,11.1 35.4,3.1" />
        <polygon fill="#0078D4" points="11.3,3.1 15.6,11.1 0.2,23.3 0.2,3.1" />
        <polygon fill="#0364B8" points="-0.8,24 15.6,11.1 16.5,37.1" />
        <polygon fill="#14447D" points="-0.8,24 16.5,37.1 11.5,44.8 0.2,45.2" />
        <polygon fill="#0F335E" points="11.5,44.8 16.5,37.1 36.2,45.2" />
        <polygon fill="#0364B8" points="16.5,37.1 36.7,24 36.2,45.2" />
        <polygon fill="#28A8EA" points="16.5,37.1 15.6,11.1 36.7,24" />
        <polygon fill="#50D9FF" points="15.6,11.1 36.2,2.8 36.7,24" />
        <polygon fill="#28A8EA" points="36.7,24 36.2,2.8 48.1,3.1 48.1,24" />
        <polygon fill="#0078D4" points="36.7,24 36.2,45.9 47.5,45.9 48.1,24" />
      </g>
    </svg>
  )
}

/**
 * Microsoft Outlook product mark.
 *
 * Source: Microsoft's official `logo-outlook.svg` docs asset,
 * https://github.com/OfficeDev/office-js-docs-pr/blob/main/docs/images/index/logo-outlook.svg
 * (raw: https://raw.githubusercontent.com/OfficeDev/office-js-docs-pr/main/docs/images/index/logo-outlook.svg).
 * Path data, fill colors, opacities, gradient stops, and the `0 0 64 64`
 * viewBox are copied verbatim; only the gradient id was namespaced and the
 * source's `<title>` element dropped. Provenance note only — not an
 * endorsement by Microsoft.
 */
export function MicrosoftOutlookIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 64 64"
      aria-hidden="true"
      className={className}
      {...rest}
    >
      <defs>
        <linearGradient
          id={MICROSOFT_OUTLOOK_GRADIENT_ID}
          x1="38"
          y1="33"
          x2="38"
          y2="56"
          gradientUnits="userSpaceOnUse"
        >
          <stop offset="0" stopColor="#35b8f1" />
          <stop offset="1" stopColor="#28a8ea" />
        </linearGradient>
      </defs>
      <path
        fill="#123b6d"
        d="M58.963,33.037a1.19075,1.19075,0,0,0-.57607-1.02619v-.00014l-.00626-.00362-.02279-.01331L39.62569,21.01765a2.55722,2.55722,0,0,0-.25114-.14728h-.00007a2.52872,2.52872,0,0,0-2.30451,0h-.00014a2.555,2.555,0,0,0-.25107.14728L18.08661,31.99378l-.02279.01331-.00626.00362v.00014a1.20191,1.20191,0,0,0,.02912,2.06945L36.81876,45.05642a2.58192,2.58192,0,0,0,.25107.14714l.00014.00014a2.52872,2.52872,0,0,0,2.30451,0l.00007-.00014a2.58419,2.58419,0,0,0,.25114-.14714L58.35777,34.0803A1.19026,1.19026,0,0,0,58.963,33.037Z"
      />
      <rect
        x="19.55556"
        y="25.77778"
        width="12.44444"
        height="11.4074"
        fill="#0364b8"
      />
      <path
        fill="#0358a7"
        d="M57,15V10.33333A2.35445,2.35445,0,0,0,54.625,8L21.375,8A2.35445,2.35445,0,0,0,19,10.3333V15Z"
      />
      <rect x="19" y="14" width="13" height="12" fill="#0078d4" />
      <rect x="32" y="14" width="13" height="12" fill="#28a8ea" />
      <rect x="45" y="14" width="12" height="12" fill="#50d9ff" />
      <rect x="45" y="26" width="12" height="12" fill="#28a8ea" />
      <rect x="32" y="26" width="13" height="12" fill="#0078d4" />
      <rect x="32" y="38" width="13" height="12" fill="#0364b8" />
      <rect
        x="19.55556"
        y="37.18519"
        width="12.44444"
        height="10.37037"
        fill="#14447d"
      />
      <rect x="45" y="38" width="12" height="11" fill="#0078d4" />
      <path
        fill={`url(#${MICROSOFT_OUTLOOK_GRADIENT_ID})`}
        d="M58.4165,33.94727v.001l-.023.0127-.00585.00293L39.4209,44.10742a2.74007,2.74007,0,0,1-.25391.13574h0A2.7542,2.7542,0,0,1,38,44.5c-.023,0-.04443-.00684-.06738-.00732l-1.06348-.584a2.61066,2.61066,0,0,1-.25439-.13965l-19.001-10.43213-.00586-.00293-.00928-.00537L17.00049,33H17V53.53564A2.54863,2.54863,0,0,0,19.625,56H56.44629A2.68182,2.68182,0,0,0,58,55.50977l-.04-.02149A2.40455,2.40455,0,0,0,59,53.53564V33A1.08315,1.08315,0,0,1,58.4165,33.94727Z"
      />
      <path
        fill="#1490df"
        d="M58.41667,33.94752v.00082l-.02318.0124-.0058.00311L39.42115,44.10723a2.67244,2.67244,0,0,1-.25428.136l-.00007,0a2.7788,2.7788,0,0,1-2.33332,0l-.00011-.00006a2.66723,2.66723,0,0,1-.2542-.13594L17.6126,33.96385l-.00582-.00311-.02317-.0124v-.00082A1.084,1.084,0,0,1,17.00029,33H17V53.53569A2.54844,2.54844,0,0,0,19.625,56l36.75,0A2.54844,2.54844,0,0,0,59,53.53571l0-20.53559A1.084,1.084,0,0,1,58.41667,33.94752Z"
      />
      <path
        fill="#28a8ea"
        d="M19.62974,56,56.4463,56A2.68351,2.68351,0,0,0,58,55.51L36.86893,43.90854a2.65293,2.65293,0,0,1-.25431-.13963L17.6137,33.33694l-.00582-.00319-.00908-.005L17,33V53.46559A2.58338,2.58338,0,0,0,19.62974,56Z"
      />
      <path
        fill="#0a2767"
        opacity="0.5"
        d="M57,33.56982V34.7002L39.41992,44.10986c-.08008.0503-.16992.09034-.25.13037A2.67752,2.67752,0,0,1,38,44.5h-.06006l-1.06982-.58984c-.08985-.04-.16992-.09034-.26026-.14014L19,34.1001V32.96l18.1001,9.93018c.08984.06006.1499.08984.1997.11963l.88038.48046a1.6646,1.6646,0,0,0,.56-.15039C38.79,43.31006,53.18994,35.60986,57,33.56982Z"
      />
      <path
        opacity="0.2"
        d="M33,20.33008V46.66992a1.73444,1.73444,0,0,1-.04.3999A2.31378,2.31378,0,0,1,30.66992,49H17V33l.50977.28027A1.0108,1.0108,0,0,1,17.48,33.04a1.19309,1.19309,0,0,1,.58008-1.03027c.00976-.00977.02-.00977.02978-.01954l1.47022-.86035V26H19V18H30.66992A2.326,2.326,0,0,1,33,20.33008Z"
      />
      <path
        opacity="0.1"
        d="M34,20.33008V44.66992A3.36171,3.36171,0,0,1,30.66992,48H17V33l.50977.28027A1.0108,1.0108,0,0,1,17.48,33.04a1.19309,1.19309,0,0,1,.58008-1.03027c.00976-.00977.02-.00977.02978-.01954l1.47022-.86035V26H19V17H30.66992A3.34177,3.34177,0,0,1,34,20.33008Z"
      />
      <path
        opacity="0.2"
        d="M33,20.33008V44.66992A2.326,2.326,0,0,1,30.66992,47H17V33l.50977.28027A1.0108,1.0108,0,0,1,17.48,33.04a1.19309,1.19309,0,0,1,.58008-1.03027c.00976-.00977.02-.00977.02978-.01954l1.47022-.86035V26H19V18H30.66992A2.326,2.326,0,0,1,33,20.33008Z"
      />
      <path
        opacity="0.1"
        d="M32,20.33008V44.66992A2.326,2.326,0,0,1,29.66992,47H17V33l.50977.28027A1.0108,1.0108,0,0,1,17.48,33.04a1.19309,1.19309,0,0,1,.58008-1.03027c.00976-.00977.02-.00977.02978-.01954l1.47022-.86035V26H19V18H29.66992A2.326,2.326,0,0,1,32,20.33008Z"
      />
      <rect x="4" y="18" width="28" height="28" rx="2.33333" fill="#0f78d4" />
      <path
        fill="#fff"
        d="M11.73084,28.24309A6.34184,6.34184,0,0,1,14.22112,25.492,7.53053,7.53053,0,0,1,18.179,24.5a7.00239,7.00239,0,0,1,3.66128.94089,6.27763,6.27763,0,0,1,2.4238,2.62834,8.48865,8.48865,0,0,1,.84884,3.86581,8.9505,8.9505,0,0,1-.87441,4.04479,6.42925,6.42925,0,0,1-2.49539,2.72038,7.27893,7.27893,0,0,1-3.79934.96646,7.17188,7.17188,0,0,1-3.74309-.95112,6.37644,6.37644,0,0,1-2.45448-2.63345,8.27935,8.27935,0,0,1-.85907-3.81979A9.18371,9.18371,0,0,1,11.73084,28.24309Zm2.65391,6.45836a4.11969,4.11969,0,0,0,1.4011,1.81018,3.65747,3.65747,0,0,0,2.18858.65964,3.84171,3.84171,0,0,0,2.33688-.68009,3.94748,3.94748,0,0,0,1.36019-1.8153,7.01546,7.01546,0,0,0,.43465-2.52607,7.67843,7.67843,0,0,0-.40908-2.55676,4.0475,4.0475,0,0,0-1.31417-1.88177,3.6208,3.6208,0,0,0-2.31642-.71589,3.78108,3.78108,0,0,0-2.23972.66476A4.15708,4.15708,0,0,0,14.395,29.48567a7.24314,7.24314,0,0,0-.01023,5.21578Z"
      />
      <path
        opacity="0.05"
        d="M40.417,43.57471l-.99609.53271A2.721,2.721,0,0,1,38,44.5l-.05518-.001L57.96533,55.49121a2.4383,2.4383,0,0,0,1.01026-1.72705Z"
      />
      <path
        opacity="0.05"
        d="M57.96875,55.49316a2.53779,2.53779,0,0,0,.69873-.75732L39.36475,44.13965c-.06446.03662-.12989.07178-.19776.10351A2.7542,2.7542,0,0,1,38,44.5l-.05518-.001Z"
      />
    </svg>
  )
}

/**
 * Microsoft Intune product mark.
 *
 * Source: Microsoft's official Azure architecture icon set,
 * https://arch-center.azureedge.net/icons/Azure_Public_Service_Icons_V25.zip
 * (`Icons/intune/10329-icon-service-Intune.svg`). Shapes, fill colors,
 * gradient stops, and the `0 0 18 18` viewBox are copied verbatim; only the
 * gradient ids were namespaced and the title renamed. Provenance note only —
 * not an endorsement by Microsoft.
 */
export function MicrosoftIntuneIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 18 18"
      className={className}
      {...rest}
    >
      <title>Microsoft Intune</title>
      <defs>
        <linearGradient
          id={MICROSOFT_INTUNE_SCREEN_GRADIENT_ID}
          x1="8.05"
          y1="11.32"
          x2="8.05"
          y2="1.26"
          gradientUnits="userSpaceOnUse"
        >
          <stop offset="0" stopColor="#0078d4" />
          <stop offset="0.82" stopColor="#5ea0ef" />
        </linearGradient>
        <linearGradient
          id={MICROSOFT_INTUNE_STAND_GRADIENT_ID}
          x1="8.05"
          y1="15.21"
          x2="8.05"
          y2="11.32"
          gradientUnits="userSpaceOnUse"
        >
          <stop offset="0" stopColor="#1490df" />
          <stop offset="0.98" stopColor="#1f56a3" />
        </linearGradient>
        <linearGradient
          id={MICROSOFT_INTUNE_USER_GRADIENT_ID}
          x1="8.05"
          y1="7.87"
          x2="8.05"
          y2="4.94"
          gradientUnits="userSpaceOnUse"
        >
          <stop offset="0" stopColor="#d2ebff" />
          <stop offset="1" stopColor="#f0fffd" />
        </linearGradient>
      </defs>
      <rect
        x="0.5"
        y="1.26"
        width="15.1"
        height="10.06"
        rx="0.5"
        fill={`url(#${MICROSOFT_INTUNE_SCREEN_GRADIENT_ID})`}
      />
      <rect
        x="1.34"
        y="2.1"
        width="13.42"
        height="8.39"
        rx="0.28"
        fill="#fff"
      />
      <path
        d="M11.08,14.37c-1.5-.23-1.56-1.31-1.55-3h-3c0,1.74-.06,2.82-1.55,3a.87.87,0,0,0-.74.84h7.54A.88.88,0,0,0,11.08,14.37Z"
        fill={`url(#${MICROSOFT_INTUNE_STAND_GRADIENT_ID})`}
      />
      <path
        d="M17.17,5.91H10.29a2.31,2.31,0,1,0,0,.92H11v9.58a.33.33,0,0,0,.33.33h5.83a.33.33,0,0,0,.33-.33V6.24A.33.33,0,0,0,17.17,5.91Z"
        fill="#32bedd"
      />
      <rect
        x="11.62"
        y="6.82"
        width="5.27"
        height="8.7"
        rx="0.12"
        fill="#fff"
      />
      <circle
        cx="8.05"
        cy="6.41"
        r="1.46"
        opacity="0.9"
        fill={`url(#${MICROSOFT_INTUNE_USER_GRADIENT_ID})`}
      />
      <path
        d="M14.88,10.82,13.76,9.7a.06.06,0,0,0-.1.05v.68a.06.06,0,0,1-.06.06H11v.83H13.6a.06.06,0,0,1,.06.06v.69a.06.06,0,0,0,.1,0L14.88,11A.12.12,0,0,0,14.88,10.82Z"
        fill="#0078d4"
      />
    </svg>
  )
}

/**
 * Microsoft OneDrive product mark.
 *
 * Source: Microsoft's official Fluent brand icon,
 * https://res.cdn.office.net/files/fabric-cdn-prod_20230815.002/assets/brand-icons/product/svg/onedrive_48x1.svg.
 * Path data, fill colors, and the `0 0 48 48` viewBox are copied verbatim;
 * only the transparent bounding-box path was dropped and a title added.
 * Provenance note only — not an endorsement by Microsoft.
 */
export function MicrosoftOneDriveIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 48 48"
      className={className}
      {...rest}
    >
      <title>Microsoft OneDrive</title>
      <path
        d="M28 27s8.854-6.054 9.045-6.041A13.126 13.126 0 0 0 13.366 17h.134z"
        fill="#0364b8"
      />
      <path
        d="M19.016 18.564A10.447 10.447 0 0 0 13.5 17h-.134a10.5 10.5 0 0 0-8.479 16.5L19 32l8.833-8.155z"
        fill="#0f78d4"
      />
      <path
        d="M37.045 20.959a8.455 8.455 0 0 0-.576-.021 8.506 8.506 0 0 0-3.382.7l-5.254 2.21L34 31l9.98 2.517a8.532 8.532 0 0 0-6.935-12.558z"
        fill="#1490df"
      />
      <path
        d="M36.529 29.054l-2.178-1.3-4.994-2.991-1.524-.913-4.019 1.692-7.7 3.238-3.452 1.45-7.775 3.27A10.484 10.484 0 0 0 13.5 38h22.969a8.531 8.531 0 0 0 7.511-4.483z"
        fill="#28a8ea"
      />
    </svg>
  )
}

export function MicrosoftTeamsIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 2228.8 2073.3"
      className={className}
      {...rest}
    >
      <path
        fill="#5059C9"
        d="M1555 778h575c55 0 99 44 99 98v524c0 200-162 362-362 362h-2a362 362 0 0 1-362-362V829c0-28 23-51 52-51z"
      />
      <circle cx="1943.8" cy="440.6" r="233.3" fill="#5059C9" />
      <circle cx="1218.1" cy="336.9" r="336.9" fill="#7B83EB" />
      <path
        fill="#7B83EB"
        d="M1667 778H717c-54 1-96 45-95 99v598a585 585 0 0 0 570 598c323-8 578-275 570-598V877c2-54-41-98-95-99z"
      />
      <path
        d="M1244 778v838a95 95 0 0 1-95 95H668a614 614 0 0 1-46-236V877c-1-54 41-98 95-100h527z"
        opacity=".1"
      />
      <path
        d="M1192 778v889a95 95 0 0 1-95 95H692a672 672 0 0 1-43-103c-18-60-27-122-27-184V877c-1-54 41-98 95-100h475z"
        opacity=".2"
      />
      <path
        d="M1192 778v786c0 52-42 94-95 95H649c-18-60-27-122-27-184V877c-1-54 41-98 95-100h475z"
        opacity=".2"
      />
      <path
        d="M1140 778v786c0 52-42 94-95 95H649c-18-60-27-122-27-184V877c-1-54 41-98 95-100h423z"
        opacity=".2"
      />
      <path
        d="M1244 510v163l-26 1-26-1a337 337 0 0 1-302-258h259c52 0 95 42 95 95z"
        opacity=".1"
      />
      <path
        d="M1192 561v112a337 337 0 0 1-285-206h190c53 0 95 42 95 94z"
        opacity=".2"
      />
      <path
        d="M1192 561v112a337 337 0 0 1-285-206h190c53 0 95 42 95 94z"
        opacity=".2"
      />
      <path
        d="M1140 561v104a337 337 0 0 1-233-198h138c53 0 95 42 95 94z"
        opacity=".2"
      />
      <linearGradient
        id="a"
        x1="198.1"
        x2="942.2"
        y1="1683.1"
        y2="394.3"
        gradientTransform="matrix(1 0 0 -1 0 2075)"
        gradientUnits="userSpaceOnUse"
      >
        <stop offset="0" stopColor="#5a62c3" />
        <stop offset=".5" stopColor="#4d55bd" />
        <stop offset="1" stopColor="#3940ab" />
      </linearGradient>
      <path
        fill="url(#a)"
        d="M95 467h950c53 0 95 42 95 95v950c0 52-42 95-95 95H95c-52 0-95-43-95-95V562c0-53 43-95 95-95z"
      />
      <path fill="#FFF" d="M820 828H630v517H509V828H320V728h500v100z" />
    </svg>
  )
}

export function MicrosoftSentinelIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 18 18"
      className={className}
      {...rest}
    >
      <defs>
        <linearGradient
          id="a"
          x1="9"
          x2="9"
          y1="16.2"
          y2=".6"
          gradientUnits="userSpaceOnUse"
        >
          <stop offset="0" stopColor="#1b93eb" />
          <stop offset=".2" stopColor="#2095eb" />
          <stop offset=".4" stopColor="#2e9ced" />
          <stop offset=".7" stopColor="#45a7ef" />
          <stop offset=".9" stopColor="#64b6f1" />
          <stop offset="1" stopColor="#6bb9f2" />
        </linearGradient>
      </defs>
      <path fill="#1b93eb" d="M16 8c0 5-6 9-7 9s-7-4-7-9V2l7-1 7 2Z" />
      <path
        fill="url(#a)"
        d="M15 8c0 5-5 8-6 9-1-1-6-4-6-9V3c4 0 3-2 6-2s2 2 6 2Z"
      />
      <path
        fill="#c3f1ff"
        d="M9 7a3 3 0 0 1 3 2h2A5 5 0 0 0 4 9h2a3 3 0 0 1 3-2Z"
      />
      <circle cx="9" cy="9.4" r="1.9" fill="#fff" />
    </svg>
  )
}

export function AzureLogAnalyticsIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 24 24"
      className={className}
      {...rest}
    >
      <defs>
        <linearGradient
          id="azure-log-gradient"
          x1="12"
          x2="12"
          y1="6"
          y2="20"
          gradientUnits="userSpaceOnUse"
        >
          <stop offset="0" stopColor="#50e6ff" />
          <stop offset="1" stopColor="#0078d4" />
        </linearGradient>
      </defs>
      <rect
        x="5"
        y="15"
        width="2.5"
        height="5"
        rx="0.5"
        fill="url(#azure-log-gradient)"
      />
      <rect
        x="9"
        y="12"
        width="2.5"
        height="8"
        rx="0.5"
        fill="url(#azure-log-gradient)"
      />
      <rect
        x="13"
        y="8"
        width="2.5"
        height="12"
        rx="0.5"
        fill="url(#azure-log-gradient)"
      />
      <rect
        x="17"
        y="11"
        width="2.5"
        height="9"
        rx="0.5"
        fill="url(#azure-log-gradient)"
      />
    </svg>
  )
}

export function AzureDevOpsIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 18 18"
      className={className}
      {...rest}
    >
      <defs>
        <linearGradient
          id="azure-devops-gradient"
          x1="9"
          y1="16.97"
          x2="9"
          y2="1.03"
          gradientUnits="userSpaceOnUse"
        >
          <stop offset="0" stopColor="#0078d4" />
          <stop offset=".16" stopColor="#1380da" />
          <stop offset=".53" stopColor="#3c91e5" />
          <stop offset=".82" stopColor="#559cec" />
          <stop offset="1" stopColor="#5ea0ef" />
        </linearGradient>
      </defs>
      <path
        d="M17 4v9.74l-4 3.28-6.2-2.26V17l-3.51-4.59 10.23.8V4.44zm-3.41.49L7.85 1v2.29L2.58 4.84 1 6.87v4.61l2.26 1V6.57z"
        fill="url(#azure-devops-gradient)"
      />
    </svg>
  )
}

export function AzureManagementIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      viewBox="0 0 18 18"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      {...rest}
    >
      <path
        d="M5.33492 1.37491C5.44717 1.04229 5.75909 0.818359 6.11014 0.818359H11.25L5.91513 16.6255C5.80287 16.9581 5.49095 17.182 5.13991 17.182H1.13968C0.579936 17.182 0.185466 16.6325 0.364461 16.1022L5.33492 1.37491Z"
        fill="url(#azure-mgmt-0)"
      />
      <path
        d="M13.5517 11.4546H5.45126C5.1109 11.4546 4.94657 11.8715 5.19539 12.1037L10.4005 16.9618C10.552 17.1032 10.7515 17.1819 10.9587 17.1819H15.5453L13.5517 11.4546Z"
        fill="#0078D4"
      />
      <path
        d="M6.11014 0.818359C5.75909 0.818359 5.44717 1.04229 5.33492 1.37491L0.364461 16.1022C0.185466 16.6325 0.579936 17.182 1.13968 17.182H5.13991C5.49095 17.182 5.80287 16.9581 5.91513 16.6255L6.90327 13.6976L10.4005 16.9617C10.552 17.1032 10.7515 17.1818 10.9588 17.1818H15.5454L13.5517 11.4545H7.66032L11.25 0.818359H6.11014Z"
        fill="url(#azure-mgmt-1)"
      />
      <path
        d="M12.665 1.37478C12.5528 1.04217 12.2409 0.818237 11.8898 0.818237H6.13629H6.16254C6.51358 0.818237 6.82551 1.04217 6.93776 1.37478L11.9082 16.1021C12.0872 16.6324 11.6927 17.1819 11.133 17.1819H11.0454H16.8603C17.42 17.1819 17.8145 16.6324 17.6355 16.1021L12.665 1.37478Z"
        fill="url(#azure-mgmt-2)"
      />
      <defs>
        <linearGradient
          id="azure-mgmt-0"
          x1="6.07512"
          y1="1.38476"
          x2="0.738178"
          y2="17.1514"
          gradientUnits="userSpaceOnUse"
        >
          <stop stopColor="#114A8B" />
          <stop offset="1" stopColor="#0669BC" />
        </linearGradient>
        <linearGradient
          id="azure-mgmt-1"
          x1="10.3402"
          y1="11.4564"
          x2="9.107"
          y2="11.8734"
          gradientUnits="userSpaceOnUse"
        >
          <stop stopOpacity="0.3" />
          <stop offset="0.0711768" stopOpacity="0.2" />
          <stop offset="0.321031" stopOpacity="0.1" />
          <stop offset="0.623053" stopOpacity="0.05" />
          <stop offset="1" stopOpacity="0" />
        </linearGradient>
        <linearGradient
          id="azure-mgmt-2"
          x1="9.45858"
          y1="1.38467"
          x2="15.3168"
          y2="16.9926"
          gradientUnits="userSpaceOnUse"
        >
          <stop stopColor="#3CCBF4" />
          <stop offset="1" stopColor="#2892DF" />
        </linearGradient>
      </defs>
    </svg>
  )
}

export function SentryIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 256 227"
      preserveAspectRatio="xMidYMid"
      width="100%"
      height="100%"
      className={cn("origin-center scale-105", className)}
      {...rest}
    >
      <path
        fill="currentColor"
        d="M148.368 12.403a23.935 23.935 0 0 0-41.003 0L73.64 70.165c52.426 26.174 87.05 78.177 90.975 136.642h-23.679c-3.918-50.113-34.061-94.41-79.238-116.448l-31.213 53.97a81.595 81.595 0 0 1 47.307 62.375h-54.38a3.895 3.895 0 0 1-3.178-5.69l15.069-25.626a55.046 55.046 0 0 0-17.221-9.738L3.167 191.277a23.269 23.269 0 0 0 8.662 31.982 23.884 23.884 0 0 0 11.583 3.075h74.471a99.432 99.432 0 0 0-41.003-88.72l11.84-20.5c35.679 24.504 55.754 66.038 52.79 109.22h63.094c2.99-65.43-29.047-127.512-84.107-162.986l23.935-41.002a3.947 3.947 0 0 1 5.382-1.384c2.716 1.486 103.993 178.208 105.89 180.258a3.895 3.895 0 0 1-3.486 5.792h-24.396c.307 6.526.307 13.035 0 19.528h24.499A23.528 23.528 0 0 0 256 202.91a23.015 23.015 0 0 0-3.178-11.685L148.368 12.403Z"
      />
    </svg>
  )
}

export function WizIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 33 33"
      width="100%"
      height="100%"
      className={className}
      {...rest}
    >
      <path
        fill="#0254EC"
        d="M16.77.312c-.085-.416-.978-.416-1.063 0-.666 3.246-2.05 8.14-4.652 10.741-2.6 2.601-7.498 3.986-10.743 4.652-.416.085-.416.977 0 1.062 3.245.667 8.142 2.051 10.743 4.652 3.4 3.4 4.57 8.038 4.972 10.827.026.177.58.202.615.027.609-2.996 2-8.074 4.78-10.854 2.601-2.6 7.497-3.985 10.743-4.652.416-.085.416-.977 0-1.062-3.246-.666-8.142-2.05-10.744-4.652-2.6-2.6-3.985-7.495-4.651-10.741Z"
      />
    </svg>
  )
}

/** OpenSearch brand mark, from Simple Icons (CC0). */
export function OpenSearchIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      role="img"
      viewBox="0 0 24 24"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      {...rest}
    >
      <title>OpenSearch</title>
      <path
        fill="#005EB8"
        d="M23.1515 8.8125a.8484.8484 0 0 0-.8484.8485c0 6.982-5.6601 12.6421-12.6421 12.6421a.8485.8485 0 0 0 0 1.6969C17.5802 24 24 17.5802 24 9.661a.8485.8485 0 0 0-.8485-.8485Zm-5.121 5.4375c.816-1.3311 1.6051-3.1058 1.4498-5.5905-.3216-5.1468-4.9832-9.0512-9.3851-8.6281C8.372.1971 6.6025 1.6017 6.7598 4.1177c.0683 1.0934.6034 1.7386 1.473 2.2348.8279.4722 1.8914.7713 3.097 1.1104 1.4563.4096 3.1455.8697 4.4438 1.8265 1.5561 1.1467 2.6198 2.4759 2.2569 4.9606Zm-16.561-9C.6535 6.581-.1355 8.3558.0197 10.8405c.3216 5.1468 4.9832 9.0512 9.385 8.6281 1.7233-.1657 3.4927-1.5703 3.3355-4.0863-.0683-1.0934-.6034-1.7386-1.4731-2.2348-.8278-.4722-1.8913-.7713-3.0969-1.1104-1.4563-.4096-3.1455-.8697-4.4438-1.8265-1.5561-1.1467-2.6198-2.476-2.257-4.9606Z"
      />
    </svg>
  )
}

export function NotionIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width="100%"
      height="100%"
      viewBox="0 0 100 100"
      fill="none"
      className={className}
      {...rest}
    >
      <path
        d="M6.017 4.313l55.333 -4.087c6.797 -0.583 8.543 -0.19 12.817 2.917l17.663 12.443c2.913 2.14 3.883 2.723 3.883 5.053v68.243c0 4.277 -1.553 6.807 -6.99 7.193L24.467 99.967c-4.08 0.193 -6.023 -0.39 -8.16 -3.113L3.3 79.94c-2.333 -3.113 -3.3 -5.443 -3.3 -8.167V11.113c0 -3.497 1.553 -6.413 6.017 -6.8z"
        fill="#fff"
      />
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M61.35 0.227l-55.333 4.087C1.553 4.7 0 7.617 0 11.113v60.66c0 2.723 0.967 5.053 3.3 8.167l13.007 16.913c2.137 2.723 4.08 3.307 8.16 3.113l64.257 -3.89c5.433 -0.387 6.99 -2.917 6.99 -7.193V20.64c0 -2.21 -0.873 -2.847 -3.443 -4.733L74.167 3.143c-4.273 -3.107 -6.02 -3.5 -12.817 -2.917zM25.92 19.523c-5.247 0.353 -6.437 0.433 -9.417 -1.99L8.927 11.507c-0.77 -0.78 -0.383 -1.753 1.557 -1.947l53.193 -3.887c4.467 -0.39 6.793 1.167 8.54 2.527l9.123 6.61c0.39 0.197 1.36 1.36 0.193 1.36l-54.933 3.307 -0.68 0.047zM19.803 88.3V30.367c0 -2.53 0.777 -3.697 3.103 -3.893L86 22.78c2.14 -0.193 3.107 1.167 3.107 3.693v57.547c0 2.53 -0.39 4.67 -3.883 4.863l-60.377 3.5c-3.493 0.193 -5.043 -0.97 -5.043 -4.083zm59.6 -54.827c0.387 1.75 0 3.5 -1.75 3.7l-2.91 0.577v42.773c-2.527 1.36 -4.853 2.137 -6.797 2.137 -3.107 0 -3.883 -0.973 -6.21 -3.887l-19.03 -29.94v28.967l6.02 1.363s0 3.5 -4.857 3.5l-13.39 0.777c-0.39 -0.78 0 -2.723 1.357 -3.11l3.497 -0.97v-38.3L30.48 40.667c-0.39 -1.75 0.58 -4.277 3.3 -4.473l14.367 -0.967 19.8 30.327v-26.83l-5.047 -0.58c-0.39 -2.143 1.163 -3.7 3.103 -3.89l13.4 -0.78z"
        fill="#000"
      />
    </svg>
  )
}

export function LinearIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      fill="currentColor"
      width="100%"
      height="100%"
      viewBox="0 0 100 100"
      className={className}
      {...rest}
    >
      <path d="M1.22541 61.5228c-.2225-.9485.90748-1.5459 1.59638-.857L39.3342 97.1782c.6889.6889.0915 1.8189-.857 1.5964C20.0515 94.4522 5.54779 79.9485 1.22541 61.5228ZM.00189135 46.8891c-.01764375.2833.08887215.5599.28957165.7606L52.3503 99.7085c.2007.2007.4773.3075.7606.2896 2.3692-.1476 4.6938-.46 6.9624-.9259.7645-.157 1.0301-1.0963.4782-1.6481L2.57595 39.4485c-.55186-.5519-1.49117-.2863-1.648174.4782-.465915 2.2686-.77832 4.5932-.92588465 6.9624ZM4.21093 29.7054c-.16649.3738-.08169.8106.20765 1.1l64.77602 64.776c.2894.2894.7262.3742 1.1.2077 1.7861-.7956 3.5171-1.6927 5.1855-2.684.5521-.328.6373-1.0867.1832-1.5407L8.43566 24.3367c-.45409-.4541-1.21271-.3689-1.54074.1832-.99132 1.6684-1.88843 3.3994-2.68399 5.1855ZM12.6587 18.074c-.3701-.3701-.393-.9637-.0443-1.3541C21.7795 6.45931 35.1114 0 49.9519 0 77.5927 0 100 22.4073 100 50.0481c0 14.8405-6.4593 28.1724-16.7199 37.3375-.3903.3487-.984.3258-1.3542-.0443L12.6587 18.074Z" />
    </svg>
  )
}

export function RunRevealIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width="100%"
      height="100%"
      viewBox="0 0 80 65"
      fill="none"
      className={className}
      {...rest}
    >
      <path
        d="M52.7818 0.749144H27.8651V25.806C41.6268 25.806 52.7818 14.5883 52.7818 0.749144Z"
        fill="#A13DF7"
      />
      <path
        d="M25.7387 0.677246V64.6772H0.822021V25.7341C0.822021 11.904 11.9882 0.677246 25.7387 0.677246Z"
        fill="#A13DF7"
      />
      <path
        d="M27.9232 64.6054H52.8399V39.5485C39.0782 39.5485 27.9232 50.7663 27.9232 64.6054Z"
        fill="#A13DF7"
      />
      <path
        d="M54.9686 64.6772V0.677274H79.8853V39.6204C79.8853 53.4505 68.7191 64.6772 54.9686 64.6772Z"
        fill="#A13DF7"
      />
    </svg>
  )
}

export function SecureAnnexIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      width="100%"
      height="100%"
      viewBox="0 0 128 128"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      {...rest}
    >
      <path
        d="M39.0952 47.5685C42.3415 53.1474 50.0988 52.8835 54.41 51.0064C57.6636 48.7812 61.8374 47.7023 66.0031 48.3406C73.7329 49.5253 78.5032 56.1663 76.6579 63.1735C74.8122 70.181 67.0491 74.9014 59.319 73.7168C55.7896 73.1758 52.8782 71.4969 50.931 69.1654C45.2426 65.3145 37.7613 65.7082 32.068 67.1721L16 112H38.5607L45.9916 90.094H82.0084L89.3724 112H112L77.523 16H50.41L39.0952 47.5685Z"
        fill="#3C6E71"
      />
    </svg>
  )
}

export function TerraformIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      {...rest}
    >
      <path
        d="M14.614 8.344v6.906L8.686 11.797V4.891l5.928 3.453z"
        fill="#5c4ee5"
      />
      <path
        d="M15.264 15.25l5.928-3.453V4.891l-5.928 3.453v6.906z"
        fill="#4040b2"
      />
      <path
        d="M2.108 7.942l5.928 3.454V4.488L2.108 1.035v6.907z"
        fill="#5c4ee5"
      />
      <path
        d="M14.614 16.008l-5.928-3.453v6.903l5.926 3.452v-6.902z"
        fill="#5c4ee5"
      />
    </svg>
  )
}

export function ClickHouseIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>ClickHouse</title>
      <path fill="#FFCC01" d="M21.333 10H24v4h-2.667Z" />
      <path fill="#FFCC01" d="M16 1.335h2.667v21.33H16Z" />
      <path fill="#FFCC01" d="M10.667 1.335h2.666v21.33h-2.666Z" />
      <path fill="#FFCC01" d="M0 22.665V1.335h2.667v21.33Z" />
      <path fill="#FFCC01" d="M5.333 1.335H8v21.33H5.333Z" />
    </svg>
  )
}

export function GoogleMapsIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>Google Maps</title>
      <path
        fill="#4285F4"
        d="M19.527 4.799c1.212 2.608.937 5.678-.405 8.173-1.101 2.047-2.744 3.74-4.098 5.614-.619.858-1.244 1.75-1.669 2.727-.141.325-.263.658-.383.992-.121.333-.224.673-.34 1.008-.109.314-.236.684-.627.687h-.007c-.466-.001-.579-.53-.695-.887-.284-.874-.581-1.713-1.019-2.525-.51-.944-1.145-1.817-1.79-2.671L19.527 4.799zM8.545 7.705l-3.959 4.707c.724 1.54 1.821 2.863 2.871 4.18.247.31.494.622.737.936l4.984-5.925-.029.01c-1.741.601-3.691-.291-4.392-1.987a3.377 3.377 0 0 1-.209-.716c-.063-.437-.077-.761-.004-1.198l.001-.007zM5.492 3.149l-.003.004c-1.947 2.466-2.281 5.88-1.117 8.77l4.785-5.689-.058-.05-3.607-3.035zM14.661.436l-3.838 4.563a.295.295 0 0 1 .027-.01c1.6-.551 3.403.15 4.22 1.626.176.319.323.683.377 1.045.068.446.085.773.012 1.22l-.003.016 3.836-4.561A8.382 8.382 0 0 0 14.67.439l-.009-.003zM9.466 5.868L14.162.285l-.047-.012A8.31 8.31 0 0 0 11.986 0a8.439 8.439 0 0 0-6.169 2.766l-.016.018 3.665 3.084z"
      />
    </svg>
  )
}

export function HackerOneIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>HackerOne</title>
      <path
        fill="currentColor"
        d="M7.207 0c-.4836 0-.8774.1018-1.1823.3002-.3044.2003-.4592.4627-.4592.7798v21.809c0 .2766.1581.5277.4752.7609.315.2335.7031.3501 1.1664.3501.4427 0 .8306-.1166 1.1678-.3501.3352-.231.5058-.4843.5058-.761V1.0815c0-.319-.1623-.5769-.4893-.7813C8.0644.1018 7.6702 0 7.207 0zm9.5234 8.662c-.4836 0-.8717.0981-1.1683.3007l-4.439 2.7822c-.1988.1861-.2841.4687-.2473.855.0342.3826.2108.747.5238 1.0907.3145.346.6662.5626 1.0684.6547.3963.0899.6973.041.8962-.143l1.7551-1.0951v9.7817c0 .2767.1522.5278.4607.761.3007.2335.6873.3501 1.1504.3501.463 0 .863-.1166 1.1983-.3501.3371-.2332.5058-.4843.5058-.761V9.7381c0-.3193-.165-.577-.4898-.7754-.3252-.2026-.7288-.3007-1.2143-.3007z"
      />
    </svg>
  )
}

export function RecordedFutureIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 45.8 43" className={className} {...rest}>
      <title>Recorded Future</title>
      <path
        fill="currentColor"
        d="M23,18.4c-1.8,0-3.3,1.5-3.3,3.3S21.2,25,23,25s3.3-1.5,3.3-3.3l0,0C26.3,19.9,24.8,18.4,23,18.4L23,18.4z"
      />
      <path
        fill="currentColor"
        d="M42.5,18.4c-1.8,0-3.3,1.5-3.3,3.3c0,1.8,1.5,3.3,3.3,3.3c1.8,0,3.3-1.5,3.3-3.3l0,0C45.8,19.9,44.3,18.4,42.5,18.4C42.5,18.4,42.5,18.4,42.5,18.4z"
      />
      <path
        fill="currentColor"
        d="M3.3,18.4c-1.8,0-3.3,1.5-3.3,3.3C0,23.5,1.5,25,3.3,25s3.3-1.5,3.3-3.3l0,0C6.6,19.9,5.1,18.4,3.3,18.4C3.3,18.4,3.3,18.4,3.3,18.4z"
      />
      <path
        fill="currentColor"
        d="M20.2,40.2L20.2,40.2v-9.7l0,0c0-1.5,1.2-2.7,2.7-2.7c1.5,0,2.7,1.2,2.7,2.7l0,0v9.7l0,0v0c0,1.5-1.2,2.7-2.7,2.7C21.4,43,20.2,41.8,20.2,40.2L20.2,40.2z"
      />
      <path
        fill="currentColor"
        d="M30,35.3L30,35.3V8.1l0,0c-0.1-1.5,1.1-2.8,2.6-2.9c1.5-0.1,2.8,1.1,2.9,2.6c0,0.1,0,0.2,0,0.3l0,0v27.1l0,0v0.1c-0.1,1.5-1.4,2.6-2.9,2.6C31.2,37.8,30.1,36.7,30,35.3L30,35.3z"
      />
      <path
        fill="currentColor"
        d="M10.4,35.3L10.4,35.3V8.1c0-1.5,1.2-2.7,2.7-2.7s2.7,1.2,2.7,2.7v27.1l0,0v0.1c0,1.5-1.2,2.7-2.7,2.7S10.4,36.8,10.4,35.3L10.4,35.3z"
      />
      <path
        fill="currentColor"
        d="M20.2,12.4L20.2,12.4V2.7l0,0c0-1.5,1.2-2.7,2.7-2.7c1.5,0,2.7,1.2,2.7,2.7l0,0v9.7l0,0v0.1c0,1.5-1.2,2.7-2.7,2.7C21.4,15.2,20.2,14,20.2,12.4L20.2,12.4z"
      />
    </svg>
  )
}

export function HaveIBeenPwnedIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>Have I Been Pwned</title>
      <path
        fill="currentColor"
        d="M1.89 3.872 0 13.598h4.7l1.889-9.726ZM7.171 8.56l-.98 5.038h4.7l.98-5.038Zm5.936 1.306-.723 3.732h4.7l.722-3.732Zm6.192 0-.723 3.732h4.7L24 9.866ZM5.912 15.09l-.979 5.038h4.7l.98-5.038z"
      />
    </svg>
  )
}

export function KubernetesIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>Kubernetes</title>
      <path
        fill="#326CE5"
        d="M10.204 14.35l.007.01-.999 2.413a5.171 5.171 0 0 1-2.075-2.597l2.578-.437.004.005a.44.44 0 0 1 .484.606zm-.833-2.129a.44.44 0 0 0 .173-.756l.002-.011L7.585 9.7a5.143 5.143 0 0 0-.73 3.255l2.514-.725.002-.009zm1.145-1.98a.44.44 0 0 0 .699-.337l.01-.005.15-2.62a5.144 5.144 0 0 0-3.01 1.442l2.147 1.523.004-.002zm.76 2.75l.723.349.722-.347.18-.78-.5-.623h-.804l-.5.623.179.779zm1.5-3.095a.44.44 0 0 0 .7.336l.008.003 2.134-1.513a5.188 5.188 0 0 0-2.992-1.442l.148 2.615.002.001zm10.876 5.97l-5.773 7.181a1.6 1.6 0 0 1-1.248.594l-9.261.003a1.6 1.6 0 0 1-1.247-.596l-5.776-7.18a1.583 1.583 0 0 1-.307-1.34L2.1 5.573c.108-.47.425-.864.863-1.073L11.305.513a1.606 1.606 0 0 1 1.385 0l8.345 3.985c.438.209.755.604.863 1.073l2.062 8.955c.108.47-.005.963-.308 1.34zm-3.289-2.057c-.042-.01-.103-.026-.145-.034-.174-.033-.315-.025-.479-.038-.35-.037-.638-.067-.895-.148-.105-.04-.18-.165-.216-.216l-.201-.059a6.45 6.45 0 0 0-.105-2.332 6.465 6.465 0 0 0-.936-2.163c.052-.047.15-.133.177-.159.008-.09.001-.183.094-.282.197-.185.444-.338.743-.522.142-.084.273-.137.415-.242.032-.024.076-.062.11-.089.24-.191.295-.52.123-.736-.172-.216-.506-.236-.745-.045-.034.027-.08.062-.111.088-.134.116-.217.23-.33.35-.246.25-.45.458-.673.609-.097.056-.239.037-.303.033l-.19.135a6.545 6.545 0 0 0-4.146-2.003l-.012-.223c-.065-.062-.143-.115-.163-.25-.022-.268.015-.557.057-.905.023-.163.061-.298.068-.475.001-.04-.001-.099-.001-.142 0-.306-.224-.555-.5-.555-.275 0-.499.249-.499.555l.001.014c0 .041-.002.092 0 .128.006.177.044.312.067.475.042.348.078.637.056.906a.545.545 0 0 1-.162.258l-.012.211a6.424 6.424 0 0 0-4.166 2.003 8.373 8.373 0 0 1-.18-.128c-.09.012-.18.04-.297-.029-.223-.15-.427-.358-.673-.608-.113-.12-.195-.234-.329-.349-.03-.026-.077-.062-.111-.088a.594.594 0 0 0-.348-.132.481.481 0 0 0-.398.176c-.172.216-.117.546.123.737l.007.005.104.083c.142.105.272.159.414.242.299.185.546.338.743.522.076.082.09.226.1.288l.16.143a6.462 6.462 0 0 0-1.02 4.506l-.208.06c-.055.072-.133.184-.215.217-.257.081-.546.11-.895.147-.164.014-.305.006-.48.039-.037.007-.09.02-.133.03l-.004.002-.007.002c-.295.071-.484.342-.423.608.061.267.349.429.645.365l.007-.001.01-.003.129-.029c.17-.046.294-.113.448-.172.33-.118.604-.217.87-.256.112-.009.23.069.288.101l.217-.037a6.5 6.5 0 0 0 2.88 3.596l-.09.218c.033.084.069.199.044.282-.097.252-.263.517-.452.813-.091.136-.185.242-.268.399-.02.037-.045.095-.064.134-.128.275-.034.591.213.71.248.12.556-.007.69-.282v-.002c.02-.039.046-.09.062-.127.07-.162.094-.301.144-.458.132-.332.205-.68.387-.897.05-.06.13-.082.215-.105l.113-.205a6.453 6.453 0 0 0 4.609.012l.106.192c.086.028.18.042.256.155.136.232.229.507.342.84.05.156.074.295.145.457.016.037.043.09.062.129.133.276.442.402.69.282.247-.118.341-.435.213-.71-.02-.039-.045-.096-.065-.134-.083-.156-.177-.261-.268-.398-.19-.296-.346-.541-.443-.793-.04-.13.007-.21.038-.294-.018-.022-.059-.144-.083-.202a6.499 6.499 0 0 0 2.88-3.622c.064.01.176.03.213.038.075-.05.144-.114.28-.104.266.039.54.138.87.256.154.06.277.128.448.173.036.01.088.019.13.028l.009.003.007.001c.297.064.584-.098.645-.365.06-.266-.128-.537-.423-.608zM16.4 9.701l-1.95 1.746v.005a.44.44 0 0 0 .173.757l.003.01 2.526.728a5.199 5.199 0 0 0-.108-1.674A5.208 5.208 0 0 0 16.4 9.7zm-4.013 5.325a.437.437 0 0 0-.404-.232.44.44 0 0 0-.372.233h-.002l-1.268 2.292a5.164 5.164 0 0 0 3.326.003l-1.27-2.296h-.01zm1.888-1.293a.44.44 0 0 0-.27.036.44.44 0 0 0-.214.572l-.003.004 1.01 2.438a5.15 5.15 0 0 0 2.081-2.615l-2.6-.44-.004.005z"
      />
    </svg>
  )
}

export function MinioIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>MinIO</title>
      <path
        fill="#C72E49"
        d="M13.2072.006c-.6216-.0478-1.2.1943-1.6211.582a2.15 2.15 0 0 0-.0938 3.0352l3.4082 3.5507a3.042 3.042 0 0 1-.664 4.6875l-.463.2383V7.2853a15.4198 15.4198 0 0 0-8.0174 10.4862v.0176l6.5487-3.3281v7.621L13.7794 24V13.6817l.8965-.4629a4.4432 4.4432 0 0 0 1.2207-7.0292l-3.371-3.5254a.7489.7489 0 0 1 .037-1.0547.7522.7522 0 0 1 1.0567.0371l.4668.4863-.006.0059 4.0704 4.2441a.0566.0566 0 0 0 .082 0 .06.06 0 0 0 0-.0703l-3.1406-5.1425-.1484.1425.1484-.1445C14.4945.3926 13.8287.0538 13.2072.006Zm-.9024 9.8652v2.9941l-4.1523 2.1484a13.9787 13.9787 0 0 1 2.7676-3.9277 14.1784 14.1784 0 0 1 1.3847-1.2148z"
      />
    </svg>
  )
}

export function MongoDbIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>MongoDB</title>
      <path
        fill="#47A248"
        d="M17.193 9.555c-1.264-5.58-4.252-7.414-4.573-8.115-.28-.394-.53-.954-.735-1.44-.036.495-.055.685-.523 1.184-.723.566-4.438 3.682-4.74 10.02-.282 5.912 4.27 9.435 4.888 9.884l.07.05A73.49 73.49 0 0111.91 24h.481c.114-1.032.284-2.056.51-3.07.417-.296.604-.463.85-.693a11.342 11.342 0 003.639-8.464c.01-.814-.103-1.662-.197-2.218zm-5.336 8.195s0-8.291.275-8.29c.213 0 .49 10.695.49 10.695-.381-.045-.765-1.76-.765-2.405z"
      />
    </svg>
  )
}

export function ZendeskIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>Zendesk</title>
      <path
        fill="currentColor"
        d="M12.914 2.904V16.29L24 2.905H12.914zM0 2.906C0 5.966 2.483 8.45 5.543 8.45s5.542-2.484 5.543-5.544H0zm11.086 4.807L0 21.096h11.086V7.713zm7.37 7.84c-3.063 0-5.542 2.48-5.542 5.543H24c0-3.06-2.48-5.543-5.543-5.543z"
      />
    </svg>
  )
}

export function ConfluenceIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>Confluence</title>
      <path
        fill="#1868DB"
        d="M.87 18.257c-.248.382-.53.875-.763 1.245a.764.764 0 0 0 .255 1.04l4.965 3.054a.764.764 0 0 0 1.058-.26c.199-.332.454-.763.733-1.221 1.967-3.247 3.945-2.853 7.508-1.146l4.957 2.337a.764.764 0 0 0 1.028-.382l2.364-5.346a.764.764 0 0 0-.382-1 599.851 599.851 0 0 1-4.965-2.361C10.911 10.97 5.224 11.185.87 18.257zM23.131 5.743c.249-.405.531-.875.764-1.25a.764.764 0 0 0-.256-1.034L18.675.404a.764.764 0 0 0-1.058.26c-.195.335-.451.763-.734 1.225-1.966 3.246-3.945 2.85-7.508 1.146L4.437.694a.764.764 0 0 0-1.027.382L1.046 6.422a.764.764 0 0 0 .382 1c1.039.49 3.105 1.467 4.965 2.361 6.698 3.246 12.392 3.029 16.738-4.04z"
      />
    </svg>
  )
}

export function OktaIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>Okta</title>
      <path
        fill="#007DC1"
        d="M12 0C5.389 0 0 5.35 0 12s5.35 12 12 12 12-5.35 12-12S18.611 0 12 0zm0 18c-3.325 0-6-2.675-6-6s2.675-6 6-6 6 2.675 6 6-2.675 6-6 6z"
      />
    </svg>
  )
}

export function VaultIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>Vault</title>
      <path
        fill="#FFEC6E"
        d="M0 0l11.955 24L24 0zm13.366 4.827h1.393v1.38h-1.393zm-2.77 5.569H9.22V8.993h1.389zm0-2.087H9.22V6.906h1.389zm0-2.086H9.22V4.819h1.389zm2.087 6.263h-1.377V11.08h1.388zm0-2.09h-1.377V8.993h1.388zm0-2.087h-1.377V6.906h1.388zm0-2.086h-1.377V4.819h1.388zm.683.683h1.393v1.389h-1.393zm0 3.475V8.993h1.389v1.388Z"
      />
    </svg>
  )
}

export function FortinetIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      role="img"
      viewBox="65.7 -11.85 78.5 78.5"
      className={className}
      {...rest}
    >
      <title>Fortinet</title>
      <path
        fill="#DA291C"
        d="M144.2 20.4v14.2H122V20.4h22.2zM93.9 54.8H116V40.6H93.9v14.2zm50.3-42.9c0-6.6-5.3-11.9-11.9-11.9h-10.2v14.2h22.1v-2.3zM93.9 0v14.2H116V0H93.9zM65.7 20.4v14.2h22.1V20.4H65.7zM122 54.8h10.2c6.6 0 11.9-5.3 11.9-11.9v-2.3H122v14.2zM65.7 42.9c0 6.6 5.3 11.9 11.9 11.9h10.2V40.6H65.7v2.3zm0-31v2.3h22.1V0H77.6C71 0 65.7 5.3 65.7 11.9z"
      />
    </svg>
  )
}

export function PaloAltoIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>Palo Alto Networks</title>
      <path
        fill="#F04E23"
        d="m10.278 15.443 1.705 1.705-3.426 3.426-3.427-3.426 8.592-8.591-1.705-1.705 3.426-3.426 3.427 3.426-8.592 8.591zM0 12.017l3.426 3.426 8.591-8.59-3.426-3.427L0 12.017zm11.983 5.13 3.426 3.427L24 11.983l-3.426-3.426-8.591 8.59z"
      />
    </svg>
  )
}

export function CriblIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      role="img"
      viewBox="0 0 16 16"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      {...rest}
    >
      <title>Cribl</title>
      <path fill="#00CCCC" d=" Product Logos" />
      <path fill="#00CCCC" d="Vector" />
      <path
        fill="#00CCCC"
        d="M2.99518 5.70585L8.75814 3.55534C8.85773 3.51856 8.86437 3.44498 8.77142 3.39146L2.9819 0.0235717C2.89227 -0.02994 2.81592 0.0135383 2.81592 0.120562V5.5821C2.81592 5.60551 2.81592 5.62892 2.8292 5.65233C2.85907 5.71253 2.93543 5.73929 2.99518 5.70919V5.70585Z"
      />
      <path
        fill="#00CCCC"
        d="M15.7726 7.46503L10.1458 4.18744C10.0395 4.13392 9.91671 4.12389 9.80052 4.15734L2.99518 6.69914C2.89227 6.74262 2.82256 6.84295 2.81592 6.95667V7.36469C2.81592 7.47172 2.90223 7.55533 3.00514 7.55533H15.7494C15.8556 7.55533 15.8656 7.51185 15.7759 7.45834L15.7726 7.46503Z"
      />
      <path
        fill="#00CCCC"
        d="M8.60872 12.4449L2.84577 10.291C2.78601 10.2609 2.70966 10.2843 2.67978 10.3479C2.66982 10.368 2.6665 10.3947 2.6665 10.4181V15.8797C2.6665 15.9867 2.73954 16.0268 2.83249 15.9766L8.62532 12.6088C8.71495 12.5552 8.71163 12.4817 8.61204 12.4449H8.60872Z"
      />
      <path
        fill="#00CCCC"
        d="M2.85573 8.43826C2.7495 8.43826 2.6665 8.52522 2.6665 8.6289V9.03692C2.67314 9.15064 2.74286 9.25097 2.84577 9.29445L9.6511 11.8363C9.76397 11.873 9.8868 11.8597 9.99635 11.8062L15.6265 8.52856C15.7162 8.47505 15.7062 8.43492 15.6 8.43492H2.85573V8.43826Z"
      />
    </svg>
  )
}

export function SysdigIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      role="img"
      viewBox="0 0 64 64"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      {...rest}
    >
      <title>Sysdig</title>
      <image
        width="64"
        height="64"
        href="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAMAAACdt4HsAAAABGdBTUEAALGPC/xhBQAAACBjSFJNAAB6JgAAgIQAAPoAAACA6AAAdTAAAOpgAAA6mAAAF3CculE8AAABYlBMVEW994u89oq++Iy++Yyj1Xi17YW++Iu48Yej1XeLtWYfKRdZdEG374a69IlpiU0dJhWAqF6LtmYaIhMAAAAFBgNadkJqi04JDAcTGQ6BqF+KtGVpik29+Iuw5oEyQSS/+YyTwWwSFw2HsGMYHxFdekQGBwSIsmS48Idee0W27oW79Im/+oyDrGFzllS89YrA+o13m1cNEQpxlFN3nFgMEAlylVMBAQAFBwSDq2ANEgpVbz4AAQC79YpKYDa27oam2noLDwh1mVbA+40EBQNffEU/Ui4SGA2HsWNwklIJCwZrjE+684k9TywZIRKOumgPFAt0mFW58ohCVzGk1ngbIxN5n1l1mla064RMZDgQFQx6n1lSazwDBAIRFwx9o1x2m1d+pV279Yl4nViy6INSajyw54I0RCaQvGqXxW8lMBttj1ELDgi99ouYxm9ukFGXxm8tOyFtjlCKtWat4n+o3Hz////msphxAAAAAWJLR0R1qGqY+wAAAAlwSFlzAAALEwAACxMBAJqcGAAAAAd0SU1FB+oMAxMoGhIRmlIAAAGkSURBVFjD7ZbnU8IwGIffgICrIESpA60TJ6LiFrfiFlFRceNGcPv/nyktmH6wNOZO/ND32g+/XJ4nTS6XBsAss/5hIbCQl85WTS7MQ4nNjqjsKEUMBjJeWXlFZd6AQHC6quyGDYR3e3B1Tc5AeK+Ia+uMG6DegzFlcDSIJBs3+BqbMKYMUnNLNhs3oNY2jcHW3sFkIGvgpw3I19llGv7agNTn94buHj5Db1+gn8sQHBgcQjyGYAgPj/AYgqFRPcNYQYMsoAzjE1rD5FQhQ1ZADGHFEJ7GqmGGJGSddWHVoDcFUnPzyq5YCCgAXlwS5AZhWc2RFasxwaoKrK2H5YaNTTVvbVv0BNEddQqxXaW/6BXkKUh7+0r2uH/4AEUQjef29IFI8/bDo29eZxETxzk+HtXyJ6eFeHkjnZ1z8BC8iHDxIPkvuXjyI0F8POIcP28x+SLyAMkrmge4vmHjfbd3Gl66TzDxxPCQoniA2GOaic+A9JSieATJ5zQDnzW8vDqFfH9ieEu9s1w1M+D7iFH9ybn2CUxX1QxoD30EDJdEs8wqYn0B9kR0moJsKkIAAAAldEVYdGRhdGU6Y3JlYXRlADIwMjYtMTItMDNUMTk6MzY6MDArMDA6MDDIEEjvAAAAJXRFWHRkYXRlOm1vZGlmeQAyMDI2LTEyLTAzVDE5OjM2OjAwKzAwOjAwuU3wUwAAAABJRU5ErkJggg=="
      />
    </svg>
  )
}

export function ProofpointIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      role="img"
      viewBox="-4.3 6.9 29.1 29.1"
      className={cn("text-[#022F2D] dark:text-white", className)}
      {...rest}
    >
      <title>Proofpoint</title>
      <path
        fill="currentColor"
        d="M14.8587 17.8897C14.8587 21.6478 13.0474 23.8784 10.27 23.8784C7.26834 23.8784 5.53751 21.74 5.53751 17.8897C5.53751 13.7454 7.18784 11.607 10.1895 11.607C13.1911 11.607 14.8874 13.7742 14.8587 17.8897ZM0 36H5.49151V25.3482C6.88307 27.4521 9.06242 28.5357 11.7766 28.5357C16.7333 28.5357 20.4997 24.2934 20.4997 17.6418C20.4997 10.9902 16.831 6.92664 11.7133 6.92664C8.97042 6.92664 7.02683 8.01026 5.3995 10.3735V7.6356H0V35.9942V36Z"
      />
    </svg>
  )
}

export function SpurIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      role="img"
      viewBox="0 -4.06 38.5645 38.5645"
      className={cn("text-[#0A0A0A] dark:text-[#FAFAFA]", className)}
      {...rest}
    >
      <title>Spur</title>
      <path
        fill="currentColor"
        d="M19.7852 0C20.1147 5.07404 20.293 10.1515 20.293 15.2256C20.293 20.2996 20.114 25.3742 19.7852 30.4482H18.7705C18.4517 25.3742 18.2627 20.2996 18.2627 15.2256C18.2627 10.1515 18.4517 5.07404 18.7705 0H19.7852ZM15.7314 13.6963C16.0219 14.1289 16.2379 14.6054 16.2393 15.1055C16.2378 15.6054 16.0219 16.0541 15.7314 16.4873L8.12012 27.3975H7.10449C7.11677 27.3747 12.4345 17.501 13.4482 16.9941V16.2334C11.9258 16.2334 0 15.7256 0 15.7256V14.7109C0 14.7109 11.9258 14.2031 13.4482 14.2031V13.4424C12.4333 12.4274 7.10449 3.03906 7.10449 3.03906H8.12012L15.7314 13.6963ZM31.46 3.03906C31.46 3.03906 26.1312 12.4274 25.1162 13.4424V14.2031C26.6386 14.2031 38.5645 14.7109 38.5645 14.7109V15.7256C38.5645 15.7256 26.6386 16.2334 25.1162 16.2334V16.9941C26.1301 18.008 31.4485 27.3772 31.46 27.3975H30.4443L22.833 16.4873C22.5426 16.0541 22.3266 15.6054 22.3252 15.1055C22.3265 14.6055 22.5425 14.1289 22.833 13.6963L30.4443 3.03906H31.46Z"
      />
    </svg>
  )
}

export function PushSecurityIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 49 22" className={className} {...rest}>
      <title>Push Security</title>
      <path
        fill="#FF4824"
        fillRule="evenodd"
        clipRule="evenodd"
        d="M0 21.98L13.6931 0H19.1522L5.45911 21.98H0ZM22.2338 0L8.54065 21.98H13.9998L27.6929 0H22.2407H22.2338ZM36.7288 21.98C43.2686 21.98 48.5883 17.051 48.5883 10.99C48.5883 4.92901 43.2686 0 36.7288 0C30.189 0 24.8694 4.92901 24.8694 10.99C24.8694 17.051 30.189 21.98 36.7288 21.98ZM31.6811 6.31327C33.0267 5.06484 34.8185 4.37918 36.7218 4.37918C38.6252 4.37918 40.417 5.06484 41.7626 6.31327C43.1082 7.56169 43.8543 9.2241 43.8543 10.99C43.8543 12.7559 43.1152 14.4183 41.7626 15.6667C40.417 16.9152 38.6252 17.6008 36.7218 17.6008C34.8185 17.6008 33.0267 16.9152 31.6811 15.6667C30.3354 14.4183 29.5964 12.7559 29.5964 10.99C29.5964 9.2241 30.3354 7.56169 31.6811 6.31327Z"
      />
    </svg>
  )
}

export function SwifIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 512 512" className={className} {...rest}>
      <title>Swif</title>
      <path
        fill="#3AE87C"
        transform="matrix(1 0 0 -1 0 512)"
        d="M209 485 c-20 -1 -41 -3 -51 -4 -22 -3 -28 -3 -45 -6 -10 -2 -14 -2 -35 -7 -16 -3 -16 -3 -46 -11 -14 -3 -16 -7 -16 -26 0 -19 1 -20 16 -30 6 -4 16 -12 24 -17 7 -5 19 -13 26 -18 7 -5 17 -12 23 -16 5 -4 15 -10 20 -14 6 -4 15 -10 20 -14 6 -4 16 -11 22 -15 6 -4 16 -12 22 -16 6 -4 16 -11 22 -15 5 -4 15 -10 20 -14 6 -4 15 -10 20 -14 15 -11 30 -21 43 -30 13 -9 28 -19 43 -30 6 -4 13 -9 16 -11 7 -5 7 -5 2 -11 -21 -26 -51 -50 -85 -66 -16 -8 -15 -8 -28 -1 -55 26 -105 81 -127 138 -1 3 -3 6 -4 8 -3 7 -3 7 -4 12 -4 9 -7 18 -8 19 0 0 -4 3 -8 5 -3 3 -11 8 -16 12 -6 4 -14 10 -20 14 -5 4 -14 10 -20 14 -5 4 -10 7 -10 7 -2 0 -1 -8 6 -40 6 -29 20 -67 33 -94 9 -18 18 -32 32 -53 37 -52 100 -99 154 -114 8 -2 9 -2 20 3 2 1 4 2 5 2 1 0 36 17 44 21 52 31 94 74 121 125 2 4 5 8 5 9 1 1 1 2 1 2 0 0 -2 2 -4 4 -3 1 -9 6 -15 10 -10 7 -22 15 -42 29 -5 4 -14 10 -20 14 -5 4 -15 10 -20 14 -15 11 -30 21 -43 30 -6 4 -16 11 -22 15 -10 7 -15 11 -41 29 -6 4 -15 11 -21 15 -6 4 -15 10 -20 14 -6 4 -15 10 -22 15 -7 5 -17 12 -22 16 -6 3 -14 9 -17 12 -11 7 -11 7 -2 8 4 1 10 1 15 2 59 8 144 8 204 1 15 -2 35 -5 42 -6 2 0 7 -1 11 -2 4 -1 8 -2 11 -2 2 -1 6 -1 9 -2 l5 -1 0 -11 c0 -16 -3 -49 -7 -67 -1 -3 -2 -8 -2 -11 -1 -3 -2 -10 -4 -16 -3 -13 -3 -11 10 -20 21 -15 31 -22 36 -25 6 -5 6 -5 8 0 1 3 2 6 2 7 1 2 2 7 5 18 1 2 2 6 2 9 1 2 2 6 2 9 2 7 4 22 7 39 1 6 3 22 4 40 1 15 1 52 0 63 -1 13 -3 15 -16 19 -10 2 -31 8 -37 9 -4 1 -8 2 -10 2 -3 1 -7 1 -10 2 -23 4 -27 5 -51 8 -47 6 -116 9 -162 6z"
      />
    </svg>
  )
}

export function TrendMicroIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>Trend Micro</title>
      <path
        fill="#D71921"
        d="M12 0C5.38 0 0 5.37 0 12C0 14.45 .734 16.72 2 18.62C1.5 17.45 1.58 15.94 2.19 14.29L2.2 14.25L2.25 14.12L2.3 14L2.32 13.95C2.54 13.4 2.82 12.83 3.16 12.26C3.21 12.16 3.25 12.07 3.3 12L1.86 12L2.21 11.21C3.4 10.88 5.38 10.22 7.27 8.39L7.32 8.39H8.32L7.03 11.14L9.1 11.14L8.72 11.96L6.66 11.96S5.69 13.9 5.36 15.28C5.11 16.82 5.36 18 6.74 18.41C7.59 18.67 8.66 18.61 9.81 18.29C12.5 17.45 15.34 15.62 17.43 13.18C20.87 9.19 20.94 5.1 17.58 4.05C15.43 3.38 12.39 4.13 9.58 5.8C13.08 3.54 16.94 2.5 19.59 3.31C20.09 3.46 20.53 3.68 20.89 3.94A11.97 11.97 0 0 0 12 0M22.17 5.63C23 7.81 21.97 11.07 19.2 14.29C15.04 19.13 8.47 22.05 4.5 20.83A4.46 4.46 0 0 1 3.24 20.21A11.96 11.96 0 0 0 12 24C18.63 24 24 18.63 24 12C24 9.66 23.33 7.5 22.17 5.63Z"
      />
    </svg>
  )
}

export function AnsibleIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>Ansible</title>
      <path
        fill="#EE0000"
        d="M10.617 11.473l4.686 3.695-3.102-7.662zM12 0C5.371 0 0 5.371 0 12s5.371 12 12 12 12-5.371 12-12S18.629 0 12 0zm5.797 17.305c-.011.471-.403.842-.875.83-.236 0-.416-.09-.664-.293l-6.19-5-2.079 5.203H6.191L11.438 5.44c.124-.314.427-.52.764-.506.326-.014.63.189.742.506l4.774 11.494c.045.111.08.234.08.348-.001.009-.001.009-.001.023z"
      />
    </svg>
  )
}

export function GrafanaIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 24 24" className={className} {...rest}>
      <title>Grafana</title>
      <path
        fill="#F46800"
        d="M23.02 10.59a8.578 8.578 0 0 0-.862-3.034 8.911 8.911 0 0 0-1.789-2.445c.337-1.342-.413-2.505-.413-2.505-1.292-.08-2.113.4-2.416.62-.052-.02-.102-.044-.154-.064-.22-.089-.446-.172-.677-.247-.231-.073-.47-.14-.711-.197a9.867 9.867 0 0 0-.875-.161C14.557.753 12.94 0 12.94 0c-1.804 1.145-2.147 2.744-2.147 2.744l-.018.093c-.098.029-.2.057-.298.088-.138.042-.275.094-.413.143-.138.055-.275.107-.41.166a8.869 8.869 0 0 0-1.557.87l-.063-.029c-2.497-.955-4.716.195-4.716.195-.203 2.658.996 4.33 1.235 4.636a11.608 11.608 0 0 0-.607 2.635C1.636 12.677.953 15.014.953 15.014c1.926 2.214 4.171 2.351 4.171 2.351.003-.002.006-.002.006-.005.285.509.615.994.986 1.446.156.19.32.371.488.548-.704 2.009.099 3.68.099 3.68 2.144.08 3.553-.937 3.849-1.173a9.784 9.784 0 0 0 3.164.501h.08l.055-.003.107-.002.103-.005.003.002c1.01 1.44 2.788 1.646 2.788 1.646 1.264-1.332 1.337-2.653 1.337-2.94v-.058c0-.02-.003-.039-.003-.06.265-.187.52-.387.758-.6a7.875 7.875 0 0 0 1.415-1.7c1.43.083 2.437-.885 2.437-.885-.236-1.49-1.085-2.216-1.264-2.354l-.018-.013-.016-.013a.217.217 0 0 1-.031-.02c.008-.092.016-.18.02-.27.011-.162.016-.323.016-.48v-.253l-.005-.098-.008-.135a1.891 1.891 0 0 0-.01-.13c-.003-.042-.008-.083-.013-.125l-.016-.124-.018-.122a6.215 6.215 0 0 0-2.032-3.73 6.015 6.015 0 0 0-3.222-1.46 6.292 6.292 0 0 0-.85-.048l-.107.002h-.063l-.044.003-.104.008a4.777 4.777 0 0 0-3.335 1.695c-.332.4-.592.84-.768 1.297a4.594 4.594 0 0 0-.312 1.817l.003.091c.005.055.007.11.013.164a3.615 3.615 0 0 0 .698 1.82 3.53 3.53 0 0 0 1.827 1.282c.33.098.66.14.971.137.039 0 .078 0 .114-.002l.063-.003c.02 0 .041-.003.062-.003.034-.002.065-.007.099-.01.007 0 .018-.003.028-.003l.031-.005.06-.008a1.18 1.18 0 0 0 .112-.02c.036-.008.072-.013.109-.024a2.634 2.634 0 0 0 .914-.415c.028-.02.056-.041.085-.065a.248.248 0 0 0 .039-.35.244.244 0 0 0-.309-.06l-.078.042c-.09.044-.184.083-.283.116a2.476 2.476 0 0 1-.475.096c-.028.003-.054.006-.083.006l-.083.002c-.026 0-.054 0-.08-.002l-.102-.006h-.012l-.024.006c-.016-.003-.031-.003-.044-.006-.031-.002-.06-.007-.091-.01a2.59 2.59 0 0 1-.724-.213 2.557 2.557 0 0 1-.667-.438 2.52 2.52 0 0 1-.805-1.475 2.306 2.306 0 0 1-.029-.444l.006-.122v-.023l.002-.031c.003-.021.003-.04.005-.06a3.163 3.163 0 0 1 1.352-2.29 3.12 3.12 0 0 1 .937-.43 2.946 2.946 0 0 1 .776-.101h.06l.07.002.045.003h.026l.07.005a4.041 4.041 0 0 1 1.635.49 3.94 3.94 0 0 1 1.602 1.662 3.77 3.77 0 0 1 .397 1.414l.005.076.003.075c.002.026.002.05.002.075 0 .024.003.052 0 .07v.065l-.002.073-.008.174a6.195 6.195 0 0 1-.08.639 5.1 5.1 0 0 1-.267.927 5.31 5.31 0 0 1-.624 1.13 5.052 5.052 0 0 1-3.237 2.014 4.82 4.82 0 0 1-.649.066l-.039.003h-.287a6.607 6.607 0 0 1-1.716-.265 6.776 6.776 0 0 1-3.4-2.274 6.75 6.75 0 0 1-.746-1.15 6.616 6.616 0 0 1-.714-2.596l-.005-.083-.002-.02v-.056l-.003-.073v-.096l-.003-.104v-.07l.003-.163c.008-.22.026-.45.054-.678a8.707 8.707 0 0 1 .28-1.355c.128-.444.286-.872.473-1.277a7.04 7.04 0 0 1 1.456-2.1 5.925 5.925 0 0 1 .953-.763c.169-.111.343-.213.524-.306.089-.05.182-.091.273-.135.047-.02.093-.042.138-.062a7.177 7.177 0 0 1 .714-.267l.145-.045c.049-.015.098-.026.148-.041.098-.029.197-.052.296-.076.049-.013.1-.02.15-.033l.15-.032.151-.028.076-.013.075-.01.153-.024c.057-.01.114-.013.171-.023l.169-.021c.036-.003.073-.008.106-.01l.073-.008.036-.003.042-.002c.057-.003.114-.008.171-.01l.086-.006h.023l.037-.003.145-.007a7.999 7.999 0 0 1 1.708.125 7.917 7.917 0 0 1 2.048.68 8.253 8.253 0 0 1 1.672 1.09l.09.077.089.078c.06.052.114.107.171.159.057.052.112.106.166.16.052.055.107.107.159.164a8.671 8.671 0 0 1 1.41 1.978c.012.026.028.052.04.078l.04.078.075.156c.023.051.05.1.07.153l.065.15a8.848 8.848 0 0 1 .45 1.34.19.19 0 0 0 .201.142.186.186 0 0 0 .172-.184c.01-.246.002-.532-.024-.856z"
      />
    </svg>
  )
}

export function PagerDutyIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      {...rest}
    >
      <path
        d="M16.965 1.18C15.085.164 13.769 0 10.683 0H3.73v14.55h6.926c2.743 0 4.8-.164 6.61-1.37 1.975-1.303 3.004-3.484 3.004-6.007 0-2.716-1.262-4.896-3.305-5.994zm-5.5 10.326h-4.21V3.113l3.977-.027c3.62-.028 5.43 1.234 5.43 4.128 0 3.113-2.248 4.292-5.197 4.292zM3.73 17.61h3.525V24H3.73Z"
        fill="#06AC38"
      />
    </svg>
  )
}

export function ExaIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      {...rest}
    >
      <path
        clipRule="evenodd"
        d="M3 0h19v1.791L13.892 12 22 22.209V24H3V0zm9.62 10.348l6.589-8.557H6.03l6.59 8.557zM5.138 3.935v7.17h5.52l-5.52-7.17zm5.52 8.96h-5.52v7.17l5.52-7.17zM6.03 22.21l6.59-8.557 6.589 8.557H6.03z"
        fill="#1F40ED"
        fillRule="evenodd"
      />
    </svg>
  )
}

export function AlertMediaIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      viewBox="0 0 52.6 52.6"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      {...rest}
    >
      <path
        d="M47.6,0H5C2.2,0,0,2.2,0,5v42.7c0,2.7,2.2,5,5,5h42.7c2.7,0,5-2.2,5-5V5C52.6,2.2,50.4,0,47.6,0M24.2,11.6h4.5c0.7,0,1.2,0.6,1.2,1.2l-1.4,18.1c0,0.7-0.6,1.2-1.2,1.2h-1.7c-0.7,0-1.2-0.6-1.2-1.2L23,12.8C22.9,12.1,23.5,11.6,24.2,11.6M13.4,36.5l-0.7,0.7c-0.2,0.2-0.5,0.2-0.7,0l0,0c-2.7-3-4.2-6.8-4.2-10.8l0,0c0-4,1.5-7.9,4.2-10.8l0,0c0.2-0.2,0.5-0.2,0.7,0l0.7,0.7c0.2,0.2,0.2,0.5,0,0.7l0,0c-2.4,2.6-3.7,5.9-3.7,9.5l0,0c0,3.5,1.3,6.9,3.7,9.5l0,0C13.5,36,13.5,36.3,13.4,36.5M16.3,34l-0.7,0.7c-0.2,0.2-0.5,0.2-0.7,0l0,0c-2.2-2.3-3.3-5.2-3.3-8.4l0,0c0-3.1,1.2-6.1,3.3-8.4l0,0c0.2-0.2,0.5-0.2,0.7,0l0.7,0.7c0.2,0.2,0.2,0.5,0,0.7l0,0c-1.8,1.9-2.8,4.4-2.8,7l0,0c0,2.6,1,5.1,2.8,7l0,0C16.5,33.5,16.5,33.8,16.3,34M19,30.9L19,30.9c0.2,0.2,0.2,0.5,0,0.7l-0.6,0.7c-0.2,0.2-0.5,0.2-0.7,0l0,0c-1.6-1.6-2.5-3.7-2.5-6l0,0c0-2.3,0.9-4.4,2.5-6l0,0c0.2-0.2,0.5-0.2,0.7,0L19,21c0.2,0.2,0.2,0.5,0,0.7l0,0c-1.2,1.2-1.9,2.9-1.9,4.6l0,0C17.1,28,17.8,29.7,19,30.9M26.4,41.2c-2.1,0-3.7-1.7-3.7-3.7c0-2.1,1.7-3.7,3.7-3.7s3.7,1.7,3.7,3.7S28.4,41.2,26.4,41.2M35,32.3c-0.2,0.2-0.5,0.2-0.7,0l-0.6-0.7c-0.2-0.2-0.2-0.5,0-0.7l0,0c1.2-1.2,1.9-2.9,1.9-4.6l0,0c0-1.7-0.7-3.4-1.9-4.6l0,0c-0.2-0.2-0.2-0.5,0-0.7l0.6-0.7c0.2-0.2,0.5-0.2,0.7,0l0,0c1.6,1.6,2.5,3.7,2.5,6l0,0C37.5,28.6,36.6,30.7,35,32.3L35,32.3zM37.7,34.7c-0.2,0.2-0.5,0.2-0.7,0L36.4,34c-0.2-0.2-0.2-0.5,0-0.7l0,0c1.8-1.9,2.8-4.4,2.8-7l0,0c0-2.6-1-5.1-2.8-7l0,0c-0.2-0.2-0.2-0.5,0-0.7l0.7-0.7c0.2-0.2,0.5-0.2,0.7,0l0,0c2.2,2.3,3.3,5.2,3.3,8.4l0,0C41.1,29.5,39.9,32.4,37.7,34.7L37.7,34.7zM44.9,26.4c0,4-1.5,7.9-4.2,10.8l0,0c-0.2,0.2-0.5,0.2-0.7,0l-0.7-0.7c-0.2-0.2-0.2-0.5,0-0.7l0,0c2.4-2.6,3.7-5.9,3.7-9.5l0,0c0-3.5-1.3-6.9-3.7-9.5l0,0c-0.2-0.2-0.2-0.5,0-0.7l0.7-0.7c0.2-0.2,0.5-0.2,0.7,0l0,0C43.4,18.5,44.9,22.3,44.9,26.4L44.9,26.4z"
        fill="#D64130"
      />
    </svg>
  )
}

export function GophishIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      viewBox="0 0 175 200"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      {...rest}
    >
      <g transform="translate(-286.786 -403.79)">
        <path
          d="M374.286 403.79l-87.5 50v100l87.5 50 87.5-50v-100l-87.5-50zm-.62 14.633l75.226 43.005v85.981l-75.226 42.99-75.225-42.99v-85.981l75.225-43.005z"
          fill="currentColor"
        />
        <path
          d="M472.126 134.444l6.911 3.808-6.753 4.081z"
          transform="matrix(.33514 0 0 .78956 188.901 398.936)"
          fill="currentColor"
          stroke="#283F50"
          strokeWidth="4"
          strokeLinecap="square"
        />
        <path
          d="M348.42 508.015v17.441-17.441z"
          fill="none"
          stroke="#283F50"
          strokeWidth="4"
        />
        <circle
          r="6.294"
          cy="456.744"
          cx="390.358"
          fill="none"
          stroke="#283F50"
          strokeWidth="4"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
        <path
          d="M390.388 527.03a20.98 20.98 0 0 1-10.49 18.17 20.98 20.98 0 0 1-20.981 0 20.98 20.98 0 0 1-10.49-18.17"
          fill="none"
          stroke="#283F50"
          strokeWidth="4"
          strokeLinecap="square"
        />
        <g stroke="#283F50">
          <path d="M390.45 463.343v61.879-61.88z" fill="none" strokeWidth="4" />
          <path
            d="M346.635 503.574l9.522 12.33-5.745-2.01-3.777-10.32z"
            fill="currentColor"
          />
        </g>
      </g>
    </svg>
  )
}

export function OnePasswordIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      role="img"
      viewBox="0 0 60 60"
      className={className}
      fillRule="evenodd"
      clipRule="evenodd"
      strokeLinejoin="round"
      strokeMiterlimit="2"
      {...rest}
    >
      <title>1Password</title>
      <g transform="matrix(-0.495868,0,0,0.495868,59.5041,-0.0218678)">
        <circle cx="60" cy="60.044" r="60" fill="white" />
      </g>
      <g transform="matrix(-48.8784,0,0,48.8784,54.1919,29.7525)">
        <circle
          cx="0.5"
          cy="0"
          r="0.5"
          fill="url(#tracecat-onepassword-blue-gradient)"
        />
      </g>
      <g transform="matrix(-0.495868,0,0,0.495868,59.5041,-0.0213719)">
        <circle cx="60" cy="60.044" r="36.429" fill="white" />
        <circle cx="60" cy="60.044" r="19.286" fill="#DCE4FA" />
      </g>
      <g transform="matrix(0,27.6269,27.6269,0,29.7517,15.9385)">
        <path
          d="M0.142,-0.154C0.092,-0.154 0.067,-0.154 0.048,-0.144C0.032,-0.136 0.018,-0.122 0.01,-0.106C0,-0.087 0,-0.062 0,-0.012L0,0.012C0,0.062 0,0.087 0.01,0.106C0.018,0.122 0.032,0.136 0.048,0.144C0.067,0.154 0.092,0.154 0.142,0.154L0.525,0.154C0.53,0.154 0.532,0.154 0.535,0.153C0.537,0.153 0.539,0.152 0.541,0.151C0.543,0.149 0.545,0.148 0.548,0.144L0.592,0.101C0.6,0.092 0.604,0.088 0.609,0.087C0.613,0.085 0.618,0.085 0.622,0.087C0.627,0.088 0.631,0.092 0.639,0.101L0.683,0.144C0.686,0.148 0.688,0.149 0.69,0.151C0.692,0.152 0.694,0.153 0.696,0.153C0.698,0.154 0.701,0.154 0.706,0.154L0.858,0.154C0.908,0.154 0.933,0.154 0.952,0.144C0.968,0.136 0.982,0.122 0.99,0.106C1,0.087 1,0.062 1,0.012L1,-0.012C1,-0.062 1,-0.087 0.99,-0.106C0.982,-0.122 0.968,-0.136 0.952,-0.144C0.933,-0.154 0.908,-0.154 0.858,-0.154L0.475,-0.154C0.47,-0.154 0.468,-0.154 0.465,-0.153C0.463,-0.153 0.461,-0.152 0.459,-0.151C0.457,-0.149 0.455,-0.148 0.452,-0.144L0.408,-0.1C0.4,-0.092 0.396,-0.088 0.391,-0.087C0.387,-0.085 0.382,-0.085 0.378,-0.087C0.373,-0.088 0.369,-0.092 0.361,-0.1L0.317,-0.144C0.314,-0.148 0.312,-0.149 0.31,-0.151C0.308,-0.152 0.306,-0.153 0.304,-0.153C0.302,-0.154 0.299,-0.154 0.294,-0.154L0.142,-0.154Z"
          fill="url(#tracecat-onepassword-keyhole-gradient)"
          fillRule="nonzero"
        />
      </g>
      <defs>
        <linearGradient
          id="tracecat-onepassword-blue-gradient"
          x1="0"
          y1="0"
          x2="1"
          y2="0"
          gradientUnits="userSpaceOnUse"
          gradientTransform="matrix(6.12323e-17,1,-1,6.12323e-17,0.50001,-0.50001)"
        >
          <stop offset="0" stopColor="#1D48F5" />
          <stop offset="1" stopColor="#499FF5" />
        </linearGradient>
        <linearGradient
          id="tracecat-onepassword-keyhole-gradient"
          x1="0"
          y1="0"
          x2="1"
          y2="0"
          gradientUnits="userSpaceOnUse"
          gradientTransform="matrix(1,0,0,1,0,3.41026e-05)"
        >
          <stop offset="0" stopColor="#151729" />
          <stop offset="1" stopColor="#1B1C33" />
        </linearGradient>
      </defs>
    </svg>
  )
}

/** TypeSafe AI logo. */
export function TypeSafeIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 21 32" className={className} {...rest}>
      <title>TypeSafe AI</title>
      <path
        fill="currentColor"
        fillRule="evenodd"
        clipRule="evenodd"
        d="M10.3604 0.0713094C10.5495 -0.0544688 10.7065 -0.0082915 10.7568 0.166036L15.5703 2.79201L15.3301 3.23049L15.748 2.95315V8.80959L20.542 11.4248L20.2236 12.0078L20.7422 11.6631V23.6133C20.7422 23.8894 20.5559 24.2375 20.3262 24.3906L10.3828 31.0205V30.4024L10.1201 30.8848L5.32324 28.2686C5.12353 28.365 4.97169 28.262 4.97168 28.0117V22.1533L0.398438 19.6592C0.176221 19.7971 0 19.6973 0 19.4278V7.47756C0.000183397 7.20148 0.186363 6.85331 0.416016 6.70022L10.3604 0.0713094ZM6.26953 27.6455L10.4902 29.9473L19.4336 23.9854L15.2119 21.6836L6.26953 27.6455ZM10.7754 12.7432V18.2178C10.7753 18.4938 10.589 18.842 10.3594 18.9951L5.80371 22.0322V26.9571L14.915 20.8819V9.98342L10.7754 12.7432ZM15.7471 20.8272C15.7471 20.8297 15.7461 20.8324 15.7461 20.835L19.9102 23.1065V12.2188L15.7471 9.94826V20.8272ZM1.33984 19.0332L5.40137 21.249L9.43457 18.5596L5.37305 16.3447L1.33984 19.0332ZM0.832031 7.42287V18.3731L4.97168 15.6133V10.1387C4.97179 9.86264 5.15806 9.51452 5.3877 9.36135L9.94434 6.32424V1.34865L0.832031 7.42287ZM5.80371 15.4395L9.94336 17.6973V12.9131L5.80371 10.6553V15.4395ZM6.27148 9.7715L10.335 11.9883C10.3433 11.9822 10.3509 11.9754 10.3594 11.9697L14.374 9.29104L10.3135 7.07717L6.27148 9.7715ZM10.7764 6.18947L14.916 8.44729V3.57326L10.7764 1.31643V6.18947Z"
      />
    </svg>
  )
}

export function DatabricksIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 104.26 112.97" className={className} {...rest}>
      <title>Databricks</title>
      <polygon
        fill="#FF3621"
        points="0 29.44 0 32.84 52.13 62.25 98.69 35.96 98.7 46.58 52.13 73.04 2.62 44.91 0 46.37 0 66.72 52.13 96.06 98.69 69.86 98.7 80.4 52.13 106.86 2.62 78.73 0 80.19 0 83.64 52.13 112.97 104.26 83.64 104.26 63.27 101.63 61.82 52.13 89.95 5.56 63.49 5.56 53 52.13 79.17 104.26 49.83 104.26 29.76 101.63 28.3 52.13 56.44 7.95 31.33 52.13 6.38 88.52 26.94 91.7 25.15 91.7 22.35 52.13 0 0 29.44"
      />
    </svg>
  )
}

/** Deel wordmark; the official mark is monochrome with a white variant for dark mode. */
export function ZoomIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 90.6 20.6"
      className={className}
      {...rest}
    >
      <title>Zoom</title>
      <path
        fill="#0B5CFF"
        d="M19,20.33H2.89A2.89,2.89,0,0,1,.31,18.82a2.81,2.81,0,0,1,.51-3.27L12,4.33H4a4,4,0,0,1-4-4H14.85a2.89,2.89,0,0,1,2.58,1.51,2.81,2.81,0,0,1-.51,3.27L5.7,16.33H15A4,4,0,0,1,19,20.33ZM82.81,0A7.8,7.8,0,0,0,77,2.62,7.8,7.8,0,0,0,71.19,0,8,8,0,0,0,63.4,8V20.33a4,4,0,0,0,4-4V7.92A3.87,3.87,0,0,1,71.05,4a3.81,3.81,0,0,1,4,3.8v8.5a4,4,0,0,0,4,4V7.92A3.87,3.87,0,0,1,82.65,4a3.81,3.81,0,0,1,3.95,3.8v8.5a4,4,0,0,0,4,4V8A8,8,0,0,0,82.81,0ZM39.2,10.33A10.3,10.3,0,1,1,28.9,0,10.31,10.31,0,0,1,39.2,10.33Zm-4,0a6.3,6.3,0,1,0-6.3,6.3A6.31,6.31,0,0,0,35.2,10.33Zm26.2,0A10.3,10.3,0,1,1,51.1,0,10.31,10.31,0,0,1,61.4,10.33Zm-4,0a6.3,6.3,0,1,0-6.3,6.3A6.31,6.31,0,0,0,57.4,10.33Z"
      />
    </svg>
  )
}

export function DeelIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 78 27"
      fill="none"
      className={className}
      {...rest}
    >
      <path
        d="M32.9309 26.3952C30.9274 26.3952 29.1412 26.009 27.5722 25.2366C26.0032 24.4642 24.7601 23.3417 23.8428 21.8693C22.9497 20.3727 22.5031 18.5986 22.5031 16.5468C22.5031 14.3985 22.9376 12.5036 23.8066 10.8622C24.6756 9.22083 25.8825 7.95357 27.4274 7.06045C28.9963 6.1432 30.7946 5.68457 32.8223 5.68457C34.9223 5.68457 36.6844 6.1432 38.1086 7.06045C39.5327 7.95357 40.5948 9.24497 41.2948 10.9347C42.019 12.6243 42.369 14.6278 42.3448 16.9451H24.4945V13.5778H39.5568L37.4206 15.1709C37.4206 13.9881 37.2516 12.9502 36.9137 12.0571C36.5999 11.164 36.093 10.4519 35.393 9.92084C34.7171 9.3898 33.8602 9.12428 32.8223 9.12428C31.7602 9.12428 30.8308 9.41394 30.0343 9.99326C29.2377 10.5726 28.6222 11.4174 28.1877 12.5278C27.7532 13.6381 27.536 14.9416 27.536 16.4382C27.536 17.7658 27.7653 18.9124 28.2239 19.8779C28.7067 20.8434 29.3584 21.5796 30.1791 22.0865C31.024 22.5693 31.9533 22.8107 32.9671 22.8107C34.3671 22.8107 35.5258 22.4366 36.443 21.6883C37.3844 20.9158 38.0723 19.9503 38.5068 18.7917L42.5983 21.2538C41.4396 22.9917 40.0275 24.2831 38.362 25.128C36.7206 25.9728 34.9102 26.3952 32.9309 26.3952Z"
        className="fill-[#1B1B1B] dark:fill-white"
      />
      <path
        d="M54.2042 26.3952C52.2007 26.3952 50.4145 26.009 48.8455 25.2366C47.2765 24.4642 46.0334 23.3417 45.1161 21.8693C44.223 20.3727 43.7764 18.5986 43.7764 16.5468C43.7764 14.3985 44.2109 12.5036 45.0799 10.8622C45.9489 9.22083 47.1558 7.95357 48.7006 7.06045C50.2696 6.1432 52.0679 5.68457 54.0956 5.68457C56.1956 5.68457 57.9577 6.1432 59.3818 7.06045C60.806 7.95357 61.8681 9.24497 62.5681 10.9347C63.2922 12.6243 63.6423 14.6278 63.6181 16.9451H45.7678V13.5778H60.8301L58.6939 15.1709C58.6939 13.9881 58.5249 12.9502 58.187 12.0571C57.8732 11.164 57.3663 10.4519 56.6663 9.92084C55.9904 9.3898 55.1335 9.12428 54.0956 9.12428C53.0335 9.12428 52.1041 9.41394 51.3076 9.99326C50.511 10.5726 49.8955 11.4174 49.461 12.5278C49.0265 13.6381 48.8093 14.9416 48.8093 16.4382C48.8093 17.7658 49.0386 18.9124 49.4972 19.8779C49.98 20.8434 50.6317 21.5796 51.4524 22.0865C52.2972 22.5693 53.2266 22.8107 54.2404 22.8107C55.6404 22.8107 56.799 22.4366 57.7163 21.6883C58.6577 20.9158 59.3456 19.9503 59.7801 18.7917L63.8716 21.2538C62.7129 22.9917 61.3008 24.2831 59.6353 25.128C57.9939 25.9728 56.1835 26.3952 54.2042 26.3952Z"
        className="fill-[#1B1B1B] dark:fill-white"
      />
      <path
        d="M65.2308 0H70.0826V21.1814C70.0826 22.8952 70.167 24.4642 70.336 25.8883H65.2308V0Z"
        className="fill-[#1B1B1B] dark:fill-white"
      />
      <path
        d="M0 16.0536C0 8.88282 4.57742 5.69628 9.59667 5.69628C14.1776 5.69628 16.1093 8.60687 16.1093 8.60687V0.00960845H21.0708V21.1967C21.0708 22.9359 21.1306 24.5052 21.252 25.9046H16.1109V23.5265C16.1109 23.5265 14.1423 26.411 9.59829 26.411C4.75405 26.411 0 23.6312 0 16.0536ZM10.8639 22.604C14.3778 22.604 16.6497 19.9295 16.6497 16.0536C16.6497 12.0422 14.3762 9.5032 10.8639 9.5032C7.35158 9.5032 5.16209 11.9168 5.16209 16.0536C5.16209 20.1904 7.4438 22.604 10.8639 22.604Z"
        className="fill-[#1B1B1B] dark:fill-white"
      />
      <path
        d="M73.2188 21.2539H77.9981V25.8885H73.2188V21.2539Z"
        className="fill-[#1B1B1B] dark:fill-white"
      />
    </svg>
  )
}

export function SalesforceIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 273 191"
      fillRule="evenodd"
      className={className}
      {...rest}
    >
      <title>Salesforce</title>
      <path
        fill="#00A1E0"
        d="m113 21.3c8.78-9.14 21-14.8 34.5-14.8 18 0 33.6 10 42 24.9a58 58 0 0 1 23.7-5.05c32.4 0 58.7 26.5 58.7 59.2s-26.3 59.2-58.7 59.2c-3.96 0-7.82-0.398-11.6-1.15-7.35 13.1-21.4 22-37.4 22a42.7 42.7 0 0 1-18.8-4.32c-7.45 17.5-24.8 29.8-45 29.8-21.1 0-39-13.3-45.9-32a45.1 45.1 0 0 1-9.34 0.972c-25.1 0-45.4-20.6-45.4-45.9 0-17 9.14-31.8 22.7-39.8a52.6 52.6 0 0 1-4.35-21c0-29.2 23.7-52.8 52.9-52.8 17.1 0 32.4 8.15 42 20.8"
      />
      <path
        fill="#FFFFFE"
        d="m39.4 99.3c-0.171 0.446 0.061 0.539 0.116 0.618 0.511 0.37 1.03 0.638 1.55 0.939 2.78 1.47 5.4 1.9 8.14 1.9 5.58 0 9.05-2.97 9.05-7.75v-0.094c0-4.42-3.92-6.03-7.58-7.18l-0.479-0.155c-2.77-0.898-5.16-1.68-5.16-3.5v-0.093c0-1.56 1.4-2.71 3.56-2.71 2.4 0 5.26 0.799 7.09 1.81 0 0 0.542 0.35 0.739-0.173 0.107-0.283 1.04-2.78 1.14-3.06 0.106-0.293-0.08-0.514-0.271-0.628-2.1-1.28-5-2.15-8-2.15l-0.557 2e-3c-5.11 0-8.68 3.09-8.68 7.51v0.095c0 4.66 3.94 6.18 7.62 7.23l0.592 0.184c2.68 0.824 5 1.54 5 3.42v0.094c0 1.73-1.51 3.02-3.93 3.02-0.941 0-3.94-0.016-7.19-2.07-0.393-0.229-0.617-0.394-0.92-0.579-0.16-0.097-0.56-0.272-0.734 0.252l-1.1 3.06m81.7 0c-0.171 0.446 0.061 0.539 0.118 0.618 0.509 0.37 1.03 0.638 1.55 0.939 2.78 1.47 5.4 1.9 8.14 1.9 5.58 0 9.05-2.97 9.05-7.75v-0.094c0-4.42-3.91-6.03-7.58-7.18l-0.479-0.155c-2.77-0.898-5.16-1.68-5.16-3.5v-0.093c0-1.56 1.4-2.71 3.56-2.71 2.4 0 5.25 0.799 7.09 1.81 0 0 0.542 0.35 0.74-0.173 0.106-0.283 1.04-2.78 1.13-3.06 0.107-0.293-0.08-0.514-0.27-0.628-2.1-1.28-5-2.15-8-2.15l-0.558 2e-3c-5.11 0-8.68 3.09-8.68 7.51v0.095c0 4.66 3.94 6.18 7.62 7.23l0.591 0.184c2.69 0.824 5 1.54 5 3.42v0.094c0 1.73-1.51 3.02-3.93 3.02-0.943 0-3.95-0.016-7.19-2.07-0.393-0.229-0.623-0.387-0.921-0.579-0.101-0.064-0.572-0.248-0.733 0.252l-1.1 3.06m55.8-9.36c0 2.7-0.504 4.83-1.49 6.34-0.984 1.49-2.47 2.22-4.54 2.22s-3.55-0.724-4.52-2.21c-0.977-1.5-1.47-3.64-1.47-6.34 0-2.7 0.496-4.82 1.47-6.31 0.968-1.48 2.44-2.19 4.52-2.19s3.56 0.717 4.54 2.19c0.992 1.49 1.49 3.61 1.49 6.31m4.66-5.01c-0.459-1.55-1.17-2.91-2.12-4.05-0.951-1.14-2.15-2.06-3.58-2.72-1.42-0.665-3.1-1-5-1s-3.57 0.337-5 1c-1.42 0.664-2.63 1.58-3.58 2.72-0.948 1.14-1.66 2.5-2.12 4.05-0.455 1.54-0.686 3.22-0.686 5.01 0 1.79 0.231 3.47 0.686 5.01 0.457 1.55 1.17 2.91 2.12 4.05 0.951 1.14 2.16 2.05 3.58 2.7 1.43 0.648 3.11 0.978 5 0.978 1.89 0 3.57-0.33 4.99-0.978 1.42-0.648 2.63-1.56 3.58-2.7 0.949-1.14 1.66-2.5 2.12-4.05 0.454-1.54 0.685-3.22 0.685-5.01 0-1.78-0.231-3.47-0.685-5.01m38.3 12.8c-0.153-0.453-0.595-0.282-0.595-0.282-0.677 0.259-1.4 0.499-2.17 0.619-0.776 0.122-1.64 0.183-2.55 0.183-2.25 0-4.05-0.671-5.33-2-1.29-1.33-2.01-3.47-2-6.37 7e-3 -2.64 0.645-4.62 1.79-6.14 1.13-1.5 2.87-2.28 5.17-2.28 1.92 0 3.39 0.223 4.93 0.705 0 0 0.365 0.159 0.54-0.322 0.409-1.13 0.711-1.94 1.15-3.18 0.124-0.355-0.18-0.505-0.291-0.548-0.604-0.236-2.03-0.623-3.11-0.786-1.01-0.154-2.18-0.234-3.5-0.234-1.96 0-3.7 0.335-5.19 0.999-1.49 0.663-2.75 1.58-3.75 2.72-1 1.14-1.76 2.5-2.27 4.05-0.505 1.54-0.76 3.23-0.76 5.02 0 3.86 1.04 6.99 3.1 9.28 2.06 2.3 5.16 3.46 9.2 3.46 2.39 0 4.84-0.483 6.6-1.18 0 0 0.336-0.162 0.19-0.554l-1.15-3.16m8.15-10.4c0.223-1.5 0.634-2.75 1.28-3.72 0.967-1.48 2.44-2.29 4.51-2.29 2.07 0 3.44 0.814 4.42 2.29 0.65 0.975 0.934 2.27 1.04 3.72l-11.3-2e-3zm15.7-3.3c-0.397-1.49-1.38-3-2.02-3.69-1.02-1.09-2.01-1.86-3-2.28a11.5 11.5 0 0 0-4.52-0.917c-1.97 0-3.76 0.333-5.21 1.01-1.45 0.682-2.67 1.61-3.63 2.77-0.959 1.16-1.68 2.53-2.14 4.1-0.46 1.55-0.692 3.25-0.692 5.03 0 1.82 0.241 3.51 0.715 5.04 0.479 1.54 1.25 2.89 2.29 4.01 1.04 1.13 2.37 2.01 3.97 2.63 1.59 0.615 3.52 0.934 5.73 0.927 4.56-0.015 6.96-1.03 7.94-1.58 0.175-0.098 0.34-0.267 0.134-0.754l-1.03-2.89c-0.158-0.431-0.594-0.275-0.594-0.275-1.13 0.422-2.73 1.18-6.48 1.17-2.45-4e-3 -4.26-0.727-5.4-1.86-1.16-1.16-1.74-2.85-1.83-5.25l15.8 0.012s0.416-4e-3 0.459-0.41c0.017-0.168 0.541-3.24-0.471-6.79zm-142 3.3c0.223-1.5 0.635-2.75 1.28-3.72 0.968-1.48 2.44-2.29 4.51-2.29 2.07 0 3.44 0.814 4.42 2.29 0.649 0.975 0.933 2.27 1.04 3.72l-11.3-2e-3zm15.7-3.3c-0.396-1.49-1.38-3-2.02-3.69-1.02-1.09-2.01-1.86-3-2.28a11.5 11.5 0 0 0-4.52-0.917c-1.97 0-3.76 0.333-5.21 1.01-1.45 0.682-2.67 1.61-3.63 2.77-0.957 1.16-1.68 2.53-2.14 4.1-0.459 1.55-0.69 3.25-0.69 5.03 0 1.82 0.239 3.51 0.716 5.04 0.478 1.54 1.25 2.89 2.28 4.01 1.04 1.13 2.37 2.01 3.97 2.63 1.59 0.615 3.51 0.934 5.73 0.927 4.56-0.015 6.96-1.03 7.94-1.58 0.174-0.098 0.34-0.267 0.133-0.754l-1.03-2.89c-0.159-0.431-0.595-0.275-0.595-0.275-1.13 0.422-2.73 1.18-6.48 1.17-2.44-4e-3 -4.26-0.727-5.4-1.86-1.16-1.16-1.74-2.85-1.83-5.25l15.8 0.012s0.416-4e-3 0.459-0.41c0.017-0.168 0.541-3.24-0.472-6.79zm-49.8 13.6c-0.619-0.494-0.705-0.615-0.91-0.936-0.313-0.483-0.473-1.17-0.473-2.05 0-1.38 0.46-2.38 1.41-3.05-0.01 2e-3 1.36-1.18 4.58-1.14a32 32 0 0 1 4.28 0.365v7.17h2e-3s-2 0.431-4.26 0.567c-3.21 0.193-4.63-0.924-4.62-0.921zm6.28-11.1c-0.64-0.047-1.47-0.07-2.46-0.07-1.35 0-2.66 0.168-3.88 0.498-1.23 0.332-2.34 0.846-3.29 1.53a7.63 7.63 0 0 0-2.29 2.6c-0.559 1.04-0.844 2.26-0.844 3.64 0 1.4 0.243 2.61 0.723 3.6a6.54 6.54 0 0 0 2.06 2.47c0.877 0.638 1.96 1.11 3.21 1.39 1.24 0.283 2.64 0.426 4.18 0.426 1.62 0 3.23-0.136 4.79-0.399a95.1 95.1 0 0 0 3.97-0.772c0.526-0.121 1.11-0.28 1.11-0.28 0.39-0.099 0.36-0.516 0.36-0.516l-9e-3 -14.4c0-3.16-0.844-5.51-2.51-6.96-1.66-1.45-4.09-2.18-7.24-2.18-1.18 0-3.09 0.16-4.23 0.389 0 0-3.44 0.668-4.86 1.78 0 0-0.312 0.192-0.142 0.627l1.12 3c0.139 0.389 0.518 0.256 0.518 0.256s0.119-0.047 0.259-0.13c3.03-1.65 6.87-1.6 6.87-1.6 1.7 0 3.02 0.345 3.9 1.02 0.861 0.661 1.3 1.66 1.3 3.76v0.667c-1.35-0.196-2.6-0.309-2.6-0.309zm127-8.13a0.428 0.428 0 0 0-0.237-0.568c-0.269-0.102-1.61-0.385-2.64-0.449-1.98-0.124-3.08 0.21-4.07 0.654-0.978 0.441-2.06 1.15-2.66 1.97l-2e-3 -1.92c0-0.264-0.187-0.477-0.453-0.477h-4.04c-0.262 0-0.452 0.213-0.452 0.477v23.5a0.48 0.48 0 0 0 0.479 0.479h4.14a0.479 0.479 0 0 0 0.478-0.479v-11.8c0-1.58 0.174-3.15 0.521-4.14 0.342-0.979 0.807-1.76 1.38-2.32a4.79 4.79 0 0 1 1.95-1.17 7.68 7.68 0 0 1 2.12-0.298c0.825 0 1.73 0.212 1.73 0.212 0.304 0.034 0.473-0.152 0.576-0.426 0.271-0.721 1.04-2.88 1.19-3.31"
      />
      <path
        fill="#FFFFFE"
        d="M162.201 67.548a13.258 13.258 0 0 0-1.559-.37 12.217 12.217 0 0 0-2.144-.166c-2.853 0-5.102.806-6.681 2.398-1.568 1.58-2.635 3.987-3.17 7.154l-.193 1.069h-3.581s-.437-.018-.529.459l-.588 3.28c-.041.314.094.51.514.508h3.486l-3.537 19.743c-.277 1.59-.594 2.898-.945 3.889-.346.978-.684 1.711-1.1 2.243-.403.515-.785.894-1.444 1.115-.544.183-1.17.267-1.856.267-.382 0-.89-.064-1.265-.139-.375-.074-.57-.158-.851-.276 0 0-.409-.156-.57.254-.131.335-1.06 2.89-1.17 3.206-.112.312.045.558.243.629.464.166.809.272 1.441.421.878.207 1.618.22 2.311.22 1.452 0 2.775-.204 3.872-.6 1.104-.399 2.065-1.094 2.915-2.035.919-1.015 1.497-2.078 2.05-3.528.547-1.437 1.013-3.221 1.386-5.3l3.554-20.109h5.196s.438.016.529-.459l.588-3.28c.041-.314-.093-.51-.515-.508h-5.043c.025-.114.254-1.888.833-3.558.247-.713.712-1.288 1.106-1.683a3.273 3.273 0 0 1 1.321-.822 5.48 5.48 0 0 1 1.693-.244c.475 0 .941.057 1.296.131.489.104.679.159.807.197.514.157.583.005.684-.244l1.206-3.312c.124-.356-.178-.506-.29-.55m-70.474 34.117c0 .264-.188.479-.452.479h-4.183c-.265 0-.453-.215-.453-.479V67.997c0-.263.188-.476.453-.476h4.183c.264 0 .452.213.452.476v33.668"
      />
    </svg>
  )
}

export function WorkdayIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 4230 2000"
      fill="none"
      className={className}
      {...rest}
    >
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M2964.3 984.7H2882.5C2866 984.7 2857 993.8 2857 1010.5V1295.8C2825.2 1249.4 2774.1 1223.7 2711.4 1223.7C2567 1223.7 2480.9 1327.9 2480.9 1507.9C2480.9 1687.8 2566.5 1791.9 2710.9 1791.9C2774.9 1791.9 2827.2 1764.9 2859.2 1718.7L2868.2 1759.7C2870.9 1775.1 2881 1782.8 2896.4 1782.8H2964.2C2980.7 1782.8 2989.7 1773.9 2989.7 1757.2V1010.5C2989.8 993.7 2981 984.7 2964.3 984.7ZM2737.9 1692.7C2666.5 1692.7 2619.1 1632.4 2619.1 1523.2V1492.4C2619.1 1383.4 2666.2 1322.9 2737.9 1322.9C2818.3 1322.9 2859.3 1380.7 2859.3 1508C2859.3 1635.3 2818.4 1692.7 2737.9 1692.7Z"
        className="fill-[#0F2E66] dark:fill-white"
      />
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M3127.7 1377.9C3148.2 1282.9 3235 1223.8 3348.8 1223.8C3494.5 1223.8 3567.3 1299.7 3567.4 1431.9V1757.1C3567.4 1773.6 3558.6 1782.7 3541.9 1782.7H3474.1C3458.7 1782.7 3448.4 1775 3445.9 1759.6L3438.2 1718.6C3406.4 1764.8 3353.9 1791.8 3288.8 1791.8C3180.2 1791.8 3108.8 1727.3 3108.8 1627.1C3108.8 1510.2 3190.6 1449.9 3363.2 1449.9H3434.6V1429.3C3434.6 1358.6 3405.1 1322.6 3349 1322.6C3304.2 1322.6 3278.7 1341.9 3265.9 1383.1C3260.7 1399.9 3251.7 1406.2 3237.7 1406.2H3150.7C3132.9 1406.2 3123.9 1394.7 3127.7 1377.9ZM3326 1692.8C3391.1 1692.8 3434.6 1653.2 3434.6 1558V1540H3368.1C3287.5 1540 3246.8 1567 3246.7 1622.2C3246.8 1665.9 3278.7 1692.8 3326 1692.8Z"
        className="fill-[#0F2E66] dark:fill-white"
      />
      <path
        d="M164.7 1782.9C149.4 1782.9 140.4 1776.5 135.4 1761.1C75.1999 1594.1 34.3999 1428.2 -7.31945e-05 1261.2C-3.90007 1244.5 3.79993 1232.9 21.5999 1232.9H104.7C120.1 1232.9 130.2 1240.6 132.9 1254.7C154.5 1373 180.2 1495 214.7 1614.6L314.3 1254.7C318.1 1240.6 328.3 1232.9 343.6 1232.9H456.1C471.4 1232.9 481.6 1240.6 485.4 1254.7L585 1614.6C619.5 1495.1 645.2 1373 666.8 1254.7C669.3 1240.6 679.7 1232.9 695 1232.9H778.1C795.9 1232.9 803.5 1244.4 799.7 1261.2C765.3 1428.2 724.5 1594.1 664.3 1761.1C659.1 1776.5 650.3 1782.9 635 1782.9H541.4C527.4 1782.9 515.9 1776.5 512.1 1761.1L399.7 1365.2L287.3 1761.1C283.5 1776.5 272 1782.9 258 1782.9H164.7Z"
        className="fill-[#0F2E66] dark:fill-white"
      />
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M1131.8 1224C975.9 1224 867.3 1337.1 867.3 1508C867.3 1678.9 975.9 1792 1131.8 1792C1287.7 1792 1396.3 1677.6 1396.3 1508C1396.3 1338.4 1287.7 1224 1131.8 1224ZM1258.2 1523.3C1258.2 1636.4 1208.4 1700.7 1131.8 1700.7C1055.2 1700.7 1005.4 1636.4 1005.4 1523.3V1492.5C1005.4 1379.4 1055.2 1315.1 1131.8 1315.1C1208.4 1315.1 1258.2 1379.4 1258.2 1492.5V1523.3Z"
        className="fill-[#0F2E66] dark:fill-white"
      />
      <path
        d="M3854.1 1771.1C3772.3 1631.1 3701.6 1451.3 3657 1261.2C3653.2 1243.1 3662.2 1232.9 3680.1 1233H3763.2C3778.5 1233 3788.8 1240.7 3791.3 1256.1C3818.1 1389.8 3860.3 1519.6 3913.9 1627.5C3961.2 1509.2 4004.7 1385.9 4027.7 1256.1C4030.3 1240.7 4040.5 1233 4055.8 1233H4141.4C4159.2 1233 4168.2 1244.6 4163 1262.5C4104.2 1497.7 4019.9 1701.9 3947.1 1858.7C3899.8 1960.2 3844.8 2000.1 3745.2 2000.1C3726.1 2000.1 3705.8 1996.2 3689.1 1992.4C3673.8 1988.6 3667.5 1978.2 3667.5 1964.1V1902.4C3667.5 1884.4 3677.9 1877.9 3695.7 1883.1C3711 1886.9 3726.3 1889.4 3740.3 1889.4C3799.1 1889.4 3819.6 1850.9 3854.1 1771.1Z"
        className="fill-[#0F2E66] dark:fill-white"
      />
      <path
        d="M1641.8 1302.3C1669.9 1257.2 1719.7 1226.4 1777.2 1226.4C1798.9 1226.4 1818 1231.6 1833.4 1243.2C1838.6 1247.1 1842.4 1252.3 1842.4 1260V1335.9C1842.4 1353.8 1834.8 1359 1815.6 1351.3C1800 1344.7 1784.7 1342.2 1766.9 1342.2C1689.1 1342.2 1644.3 1397.5 1644.3 1477.3L1644.4 1757.5C1644.4 1774 1635.6 1782.9 1618.9 1782.9H1536.9C1520.4 1782.9 1511.4 1774.1 1511.4 1757.3L1511.3 1258.6C1511.3 1242.1 1520.1 1233 1536.8 1233H1604.6C1621.3 1233 1630.3 1242 1632.8 1256.1L1641.8 1302.3Z"
        className="fill-[#0F2E66] dark:fill-white"
      />
      <path
        d="M2408.5 1752.2C2352.4 1636.6 2298.7 1556.9 2223.3 1483.6L2399.7 1265.1C2412.5 1247 2406.2 1232.9 2385.7 1232.9H2293.8C2281 1232.9 2269.5 1237.9 2261.8 1247L2082.9 1475.7V1010.6C2082.9 993.8 2073.9 984.8 2057.2 984.8H1975.4C1958.9 984.8 1949.9 993.9 1949.9 1010.6V1757.3C1949.9 1773.9 1958.7 1782.9 1975.4 1782.9H2057.2C2073.7 1782.9 2082.7 1774 2082.7 1757.3L2082.9 1505.5C2162.1 1582.5 2217 1664.7 2262.9 1767.5C2268.1 1776.6 2280.7 1782.9 2293.5 1782.9H2394.4C2414.8 1783 2418.7 1772.8 2408.5 1752.2Z"
        className="fill-[#0F2E66] dark:fill-white"
      />
      <path
        d="M1172.8 522C1423.4 271 1756.8 132.8 2111.6 132.8C2465.7 132.8 2798.7 270.7 3049.1 521.1C3192.3 664.3 3298.6 834.4 3363.5 1020.1C3366.3 1028.1 3373.7 1033.4 3382.2 1033.4H3480.6C3494 1033.4 3503.7 1020.4 3499.5 1007.6C3429.4 791.1 3308.5 592.8 3143 427.2C2867.6 151.7 2501.3 0 2111.8 0C1721.6 0 1354.6 152 1078.9 428.1C913.7 593.5 793.2 791.5 723.3 1007.5C719.2 1020.3 728.8 1033.3 742.3 1033.3H840.7C849.2 1033.3 856.6 1027.9 859.4 1020C924 834.9 1030 665 1172.8 522Z"
        fill="#FC5B05"
      />
    </svg>
  )
}

export function SnowflakeIcon({ className, ...rest }: IconProps) {
  return (
    <svg role="img" viewBox="0 0 54.26 51.02" className={className} {...rest}>
      <title>Snowflake</title>
      <path
        fill="#29B5E8"
        fillRule="evenodd"
        d="M17.566,26.44 C17.675,26.101 17.72,25.753 17.712,25.408 C17.699,25.159 17.667,24.91 17.595,24.66 C17.38,23.886 16.871,23.194 16.108,22.758 L5.253,16.547 C3.721,15.673 1.767,16.193 0.888,17.709 C0,19.223 0.524,21.157 2.056,22.033 L8.122,25.509 L2.056,28.976 C0.524,29.854 0.002,31.788 0.888,33.309 C1.767,34.821 3.721,35.338 5.253,34.464 L16.108,28.249 C16.84,27.831 17.337,27.176 17.566,26.44 L17.566,26.44 Z M20.512,32.261 C19.888,32.208 19.24,32.338 18.657,32.674 L7.794,38.882 C6.266,39.758 5.744,41.702 6.626,43.218 C7.512,44.731 9.464,45.252 10.99,44.372 L17.075,40.893 L17.075,47.845 C17.075,49.596 18.505,51.015 20.275,51.015 C22.036,51.015 23.47,49.596 23.47,47.845 L23.47,35.417 C23.47,33.748 22.165,32.378 20.512,32.261 L20.512,32.261 Z M31.636,18.754 C32.258,18.805 32.905,18.674 33.488,18.341 L44.348,12.128 C45.879,11.251 46.398,9.315 45.518,7.795 C44.637,6.281 42.683,5.762 41.155,6.637 L35.073,10.12 L35.073,3.166 C35.073,1.419 33.644,0 31.874,0 C30.104,0 28.678,1.419 28.678,3.166 L28.678,15.594 C28.678,17.261 29.98,18.633 31.636,18.754 L31.636,18.754 Z M7.794,12.128 L18.657,18.341 C19.24,18.674 19.888,18.805 20.512,18.754 C22.165,18.633 23.47,17.261 23.47,15.594 L23.47,3.166 C23.47,1.419 22.036,0 20.275,0 C18.505,0 17.075,1.419 17.075,3.166 L17.075,10.12 L10.99,6.637 C9.464,5.762 7.512,6.281 6.626,7.795 C5.744,9.315 6.266,11.251 7.794,12.128 L7.794,12.128 Z M28.208,25.483 C28.208,25.303 28.098,25.051 27.969,24.918 L26.662,23.628 C26.533,23.501 26.279,23.395 26.096,23.395 L26.046,23.395 C25.864,23.395 25.61,23.501 25.483,23.628 L24.176,24.918 C24.045,25.051 23.945,25.303 23.945,25.483 L23.945,25.534 C23.945,25.712 24.045,25.962 24.176,26.092 L25.483,27.385 C25.612,27.513 25.864,27.618 26.046,27.618 L26.096,27.618 C26.279,27.618 26.533,27.513 26.662,27.385 L27.969,26.092 C28.098,25.962 28.208,25.712 28.208,25.534 L28.208,25.483 Z M31.817,26.724 L27.302,31.193 C27.173,31.324 26.923,31.431 26.735,31.431 L26.408,31.431 L25.741,31.431 L25.408,31.431 C25.225,31.431 24.972,31.324 24.841,31.193 L20.328,26.724 C20.199,26.598 20.095,26.345 20.095,26.166 L20.095,25.836 L20.095,25.175 L20.095,24.849 C20.095,24.666 20.199,24.413 20.328,24.285 L24.841,19.817 C24.972,19.685 25.225,19.582 25.408,19.582 L25.741,19.582 L26.408,19.582 L26.735,19.582 C26.919,19.582 27.173,19.685 27.302,19.817 L31.817,24.285 C31.945,24.413 32.05,24.666 32.05,24.849 L32.05,25.175 L32.05,25.836 L32.05,26.166 C32.05,26.345 31.945,26.598 31.817,26.724 L31.817,26.724 Z M44.348,38.882 L33.488,32.674 C32.905,32.338 32.258,32.208 31.636,32.261 C29.98,32.378 28.678,33.748 28.678,35.417 L28.678,47.845 C28.678,49.596 30.104,51.015 31.874,51.015 C33.644,51.015 35.073,49.596 35.073,47.845 L35.073,40.893 L41.155,44.372 C42.683,45.252 44.637,44.731 45.518,43.218 C46.398,41.702 45.879,39.758 44.348,38.882 L44.348,38.882 Z M50.091,22.033 L44.025,25.509 L50.091,28.976 C51.623,29.854 52.147,31.788 51.261,33.309 C50.377,34.821 48.422,35.338 46.895,34.464 L36.033,28.249 C35.308,27.831 34.805,27.176 34.582,26.44 C34.476,26.101 34.427,25.753 34.439,25.408 C34.445,25.159 34.482,24.91 34.551,24.66 C34.769,23.886 35.278,23.195 36.033,22.758 L46.895,16.547 C48.422,15.673 50.377,16.193 51.261,17.709 C52.147,19.223 51.623,21.157 50.091,22.033 L50.091,22.033 Z"
      />
      <path
        fill="#29B5E8"
        fillRule="evenodd"
        d="M54.259,3.197 C54.259,4.94 53.082,6.394 51.116,6.394 C49.163,6.394 48,4.926 48,3.197 C48,1.455 49.163,0 51.116,0 C53.082,0 54.259,1.455 54.259,3.197 L54.259,3.197 Z M53.635,3.197 C53.635,1.716 52.639,0.59 51.116,0.59 C49.62,0.59 48.623,1.66 48.623,3.197 C48.623,4.665 49.62,5.804 51.116,5.804 C52.639,5.804 53.635,4.679 53.635,3.197 L53.635,3.197 Z M49.883,1.756 L51.226,1.756 C51.96,1.756 52.444,2.154 52.444,2.772 C52.444,3.156 52.251,3.444 51.96,3.622 L52.486,4.377 L52.486,4.528 L51.725,4.528 L51.212,3.801 L50.617,3.801 L50.617,4.528 L49.883,4.528 L49.883,1.756 Z M51.212,2.429 L50.617,2.429 L50.617,3.156 L51.212,3.156 C51.489,3.156 51.669,3.032 51.669,2.799 C51.669,2.552 51.503,2.429 51.212,2.429 L51.212,2.429 Z"
      />
    </svg>
  )
}

/**
 * Icon keys of the integration logos, such as `tools.slack`, sorted by name.
 * Integrations that share a logo are listed once, under the first key.
 */
export function getLogoIconKeys(): string[] {
  const seen = new Set<unknown>()
  return Object.keys(UDFIcons)
    .filter((key) => key.startsWith("tools.") && key.split(".").length === 2)
    .sort()
    .filter((key) => {
      const renderer: IconRenderer = UDFIcons[key]
      const source = renderer.source ?? renderer
      if (seen.has(source)) {
        return false
      }
      seen.add(source)
      return true
    })
}

export function HubSpotIcon({ className, ...rest }: IconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 24 24"
      className={className}
      {...rest}
    >
      <path
        fill="#FF7A59"
        d="M18.164 7.93V5.084a2.198 2.198 0 001.267-1.978v-.067A2.2 2.2 0 0017.238.845h-.067a2.2 2.2 0 00-2.193 2.193v.067a2.196 2.196 0 001.252 1.973l.013.006v2.852a6.22 6.22 0 00-2.969 1.31l.012-.01-7.828-6.095A2.497 2.497 0 104.3 4.656l-.012.006 7.697 5.991a6.176 6.176 0 00-1.038 3.446c0 1.343.425 2.588 1.147 3.607l-.013-.02-2.342 2.343a1.968 1.968 0 00-.58-.095h-.002a2.033 2.033 0 102.033 2.033 1.978 1.978 0 00-.1-.595l.005.014 2.317-2.317a6.247 6.247 0 104.782-11.134l-.036-.005zm-.964 9.378a3.206 3.206 0 113.215-3.207v.002a3.206 3.206 0 01-3.207 3.207z"
      />
    </svg>
  )
}
