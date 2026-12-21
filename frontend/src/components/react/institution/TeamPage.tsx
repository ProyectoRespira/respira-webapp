import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type FormEvent,
} from "react";

import {
  TEAM_EMAIL_MAX_LENGTH,
  TEAM_NAME_MAX_LENGTH,
  type InstitutionRole,
  type TeamMember,
} from "../../../data/institution";
import type { Lang } from "../../../i18n/config";
import { format, useInstitutionCopy } from "../../../i18n/institution";
import {
  InstitutionApiError,
  fetchTeam,
  inviteTeamMember,
} from "../../../store/institution";
import { INSTITUTION_LOGIN_PATH } from "../../../utils/institution-session";
import { PanelButton, PanelCard, PanelNotice, PanelTitle } from "./panel-ui";
import { Skeleton } from "./ui";

type Copy = ReturnType<typeof useInstitutionCopy>;

type ListState =
  | { status: "loading" }
  | { status: "ready"; members: TeamMember[] }
  | { status: "error" }
  | { status: "expired" }
  /** A backend without the Team API (#337) answers 404. */
  | { status: "unavailable" }
  /** The API refused the list: only admins may see it, whatever `/me` said. */
  | { status: "forbidden" };

const stateForError = (error: unknown): ListState => {
  if (error instanceof InstitutionApiError) {
    if (error.code === "unavailable") return { status: "unavailable" };
    if (error.code === "unauthenticated") return { status: "expired" };
    if (error.code === "forbidden") return { status: "forbidden" };
  }
  return { status: "error" };
};

/** The list in the API's order (email, case-insensitive), with one upserted. */
const withMember = (members: TeamMember[], member: TeamMember) =>
  [...members.filter((item) => item.id !== member.id), member].sort((a, b) =>
    a.email.toLowerCase().localeCompare(b.email.toLowerCase()),
  );

const FIELD =
  "w-full rounded-[10px] border-2 border-[#1B1B1A] bg-white px-3.5 py-3 text-[15px] text-[#1B1B1A] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#1B1B1A] disabled:opacity-60 aria-[invalid=true]:border-[#A3262A]";

// Enough to catch a typo before the round trip; the serializer is the
// authority and its 400 is handled below.
const EMAIL_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

/**
 * Equipo (#340): who has access to the institution's panel, and inviting one
 * more person. Admins only.
 *
 * The menu leaves the page out for a member, and a member who opens it by its
 * link gets a notice instead of the list. The API lets members read the list
 * (#337), but the page is an admin's tool, so the panel keeps it to admins;
 * inviting is refused by the API for anyone else either way.
 *
 * Bringing in a whole team at once stays in the Django Admin's Excel import
 * (#310): the page points to Respira for that rather than offering an upload.
 */
export function TeamPage({
  role,
  currentEmail,
  lang,
}: {
  role: InstitutionRole;
  /** Who is signed in, to mark their own row; `null` when `/me` does not say. */
  currentEmail: string | null;
  lang: Lang;
}) {
  const copy = useInstitutionCopy(lang);
  if (role !== "admin") {
    return (
      <PanelNotice
        title={copy.teamAdminOnlyTitle}
        body={copy.teamAdminOnlyBody}
      />
    );
  }
  return <TeamAdmin currentEmail={currentEmail} lang={lang} />;
}

function TeamAdmin({
  currentEmail,
  lang,
}: {
  currentEmail: string | null;
  lang: Lang;
}) {
  const copy = useInstitutionCopy(lang);
  const [list, setList] = useState<ListState>({ status: "loading" });
  const [inviting, setInviting] = useState(false);
  const inviteButtonRef = useRef<HTMLDivElement>(null);

  const load = useCallback(async () => {
    setList({ status: "loading" });
    try {
      setList({ status: "ready", members: await fetchTeam() });
    } catch (error) {
      setList(stateForError(error));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const closeInvite = () => {
    setInviting(false);
    // Back to the button that opened the form, so the keyboard does not land
    // at the top of the document.
    requestAnimationFrame(() =>
      inviteButtonRef.current?.querySelector("button")?.focus(),
    );
  };

  const addMember = (member: TeamMember) =>
    setList((current) =>
      current.status === "ready"
        ? { ...current, members: withMember(current.members, member) }
        : current,
    );

  // A list that failed to load is no reason to block an invite; a backend
  // without the API, an expired session or a refusal are.
  const canInvite = list.status === "ready" || list.status === "error";

  return (
    <div className="flex flex-col gap-5">
      {inviting && (
        <InviteForm onInvited={addMember} onClose={closeInvite} lang={lang} />
      )}

      <PanelCard strong labelledBy="panel-team-title">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="flex min-w-0 flex-col gap-1">
            <PanelTitle id="panel-team-title">{copy.teamTitle}</PanelTitle>
            {list.status === "ready" && (
              <span className="text-[13px] text-[#5C5752]">
                {list.members.length === 1
                  ? copy.teamCountOne
                  : format(copy.teamCount, { count: list.members.length })}
              </span>
            )}
          </div>
          {canInvite && !inviting && (
            <div ref={inviteButtonRef}>
              <PanelButton onClick={() => setInviting(true)}>
                <span aria-hidden="true">+</span> {copy.teamInviteOpen}
              </PanelButton>
            </div>
          )}
        </div>
        <p className="m-0 text-[14px] leading-[1.5] text-[#3E3A36]">
          {copy.teamIntro}
        </p>

        {list.status === "loading" && (
          <div className="flex flex-col gap-3">
            <Skeleton className="h-3 w-full" />
            <Skeleton className="h-3 w-4/5" />
            <Skeleton className="h-3 w-3/5" />
            <span className="sr-only">{copy.loading}</span>
          </div>
        )}

        {list.status === "error" && (
          <div role="alert" className="flex flex-col items-start gap-3">
            <PanelNotice title={copy.errorTitle} body={copy.errorBody} />
            <PanelButton variant="secondary" onClick={load}>
              {copy.retry}
            </PanelButton>
          </div>
        )}

        {list.status === "expired" && (
          <div className="flex flex-col items-start gap-3">
            <PanelNotice
              title={copy.sessionExpiredTitle}
              body={copy.sessionExpiredBody}
            />
            <PanelButton
              variant="secondary"
              onClick={() => window.location.assign(INSTITUTION_LOGIN_PATH)}
            >
              {copy.goToLogin}
            </PanelButton>
          </div>
        )}

        {list.status === "unavailable" && (
          <PanelNotice
            title={copy.teamUnavailableTitle}
            body={copy.teamUnavailableBody}
          />
        )}

        {list.status === "forbidden" && (
          <PanelNotice
            title={copy.teamAdminOnlyTitle}
            body={copy.teamAdminOnlyBody}
          />
        )}

        {list.status === "ready" &&
          (list.members.length === 0 ? (
            <PanelNotice
              title={copy.teamEmptyTitle}
              body={copy.teamEmptyBody}
            />
          ) : (
            <TeamTable
              members={list.members}
              currentEmail={currentEmail}
              copy={copy}
            />
          ))}

        <p className="m-0 text-[13px] leading-[1.5] text-[#5C5752]">
          {copy.teamBulkHint}
        </p>
      </PanelCard>
    </div>
  );
}

// --- Table ------------------------------------------------------------------

function TeamTable({
  members,
  currentEmail,
  copy,
}: {
  members: TeamMember[];
  currentEmail: string | null;
  copy: Copy;
}) {
  const me = currentEmail?.trim().toLowerCase();
  const isMe = (member: TeamMember) =>
    me != null && member.email.toLowerCase() === me;
  const header =
    "py-2 pr-4 text-[11px] font-bold uppercase tracking-[0.8px] text-[#5C5752]";

  return (
    <>
      {/* Below `md` a four-column table would push role and status out of
          view, so each person is a stacked row instead. Only one of the two
          is ever displayed, and `display: none` keeps the other out of the
          accessibility tree too. */}
      <ul className="m-0 flex list-none flex-col p-0 md:hidden">
        {members.map((member) => (
          <li
            key={member.id}
            className="flex flex-col gap-1 border-t border-[#EEE8E3] py-3"
          >
            <MemberName member={member} isMe={isMe(member)} copy={copy} />
            <span className="break-all text-[14px]">{member.email}</span>
            <span className="flex flex-wrap items-center gap-2 text-[13px]">
              <span>{roleLabel(member, copy)}</span>
              <StatusPill member={member} copy={copy} />
            </span>
          </li>
        ))}
      </ul>

      <table className="hidden w-full border-collapse text-left text-[14px] md:table">
        <caption className="sr-only">{copy.teamTitle}</caption>
        <thead>
          <tr>
            <th scope="col" className={header}>
              {copy.teamColName}
            </th>
            <th scope="col" className={header}>
              {copy.teamColEmail}
            </th>
            <th scope="col" className={header}>
              {copy.teamColRole}
            </th>
            <th scope="col" className={`${header} pr-0`}>
              {copy.teamColStatus}
            </th>
          </tr>
        </thead>
        <tbody>
          {members.map((member) => (
            <tr key={member.id} className="border-t border-[#EEE8E3]">
              <td className="py-3 pr-4 align-middle">
                <MemberName member={member} isMe={isMe(member)} copy={copy} />
              </td>
              <td className="break-all py-3 pr-4 align-middle">
                {member.email}
              </td>
              <td className="whitespace-nowrap py-3 pr-4 align-middle">
                {roleLabel(member, copy)}
              </td>
              <td className="whitespace-nowrap py-3 align-middle">
                <StatusPill member={member} copy={copy} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

const roleLabel = (member: TeamMember, copy: Copy) =>
  member.role === "admin" ? copy.teamRoleAdmin : copy.teamRoleMember;

function MemberName({
  member,
  isMe,
  copy,
}: {
  member: TeamMember;
  isMe: boolean;
  copy: Copy;
}) {
  const name = member.full_name.trim();
  return (
    <span className="flex flex-wrap items-center gap-2">
      {name ? (
        <span className="font-semibold">{name}</span>
      ) : (
        <span className="text-[#5C5752]">{copy.teamNoName}</span>
      )}
      {isMe && (
        <span className="rounded-full bg-[#F1ECE9] px-2 py-0.5 text-[11px] font-bold">
          {copy.teamYou}
        </span>
      )}
    </span>
  );
}

function StatusPill({ member, copy }: { member: TeamMember; copy: Copy }) {
  const active = member.status === "active";
  return (
    <span
      className={`inline-block whitespace-nowrap rounded-full px-2.5 py-1 text-[12px] font-extrabold ${
        active ? "bg-[#E3F8DF]" : "bg-[#FCEBC5]"
      }`}
    >
      {active ? copy.teamStatusActive : copy.teamStatusInvited}
    </span>
  );
}

// --- Invite form ------------------------------------------------------------

type FieldErrors = { email?: string; name?: string; form?: string };

type Outcome = { tone: "success" | "info"; message: string };

/**
 * Inviting one person. Stays open after a successful invite, emptied, so an
 * admin bringing in three people does not reopen it each time; Cancel closes
 * it.
 *
 * Every answer the API can give has its own message: invited, invited but the
 * email did not go out, already in the institution (a 200 that changes
 * nothing), an address the panel cannot invite (the generic 409, which never
 * says whose it is, and neither does this), invalid fields and the throttle.
 */
function InviteForm({
  onInvited,
  onClose,
  lang,
}: {
  onInvited: (member: TeamMember) => void;
  onClose: () => void;
  lang: Lang;
}) {
  const copy = useInstitutionCopy(lang);
  const emailId = useId();
  const emailErrorId = useId();
  const firstNameId = useId();
  const lastNameId = useId();
  const nameErrorId = useId();
  const roleName = useId();
  const emailRef = useRef<HTMLInputElement>(null);

  const [email, setEmail] = useState("");
  const [firstName, setFirstName] = useState("");
  const [lastName, setLastName] = useState("");
  const [role, setRole] = useState<InstitutionRole>("member");
  const [submitting, setSubmitting] = useState(false);
  const [errors, setErrors] = useState<FieldErrors>({});
  const [outcome, setOutcome] = useState<Outcome | null>(null);

  useEffect(() => {
    emailRef.current?.focus();
  }, []);

  const reset = () => {
    setEmail("");
    setFirstName("");
    setLastName("");
    setRole("member");
  };

  const errorsFor = (caught: unknown): FieldErrors => {
    if (!(caught instanceof InstitutionApiError)) {
      return { form: copy.teamInviteError };
    }
    if (caught.status === 409) return { email: copy.teamInviteUnavailable };
    if (caught.status === 429) return { form: copy.teamInviteThrottled };
    if (caught.code === "forbidden") return { form: copy.teamInviteForbidden };
    if (caught.code === "unavailable") {
      return { form: copy.teamUnavailableTitle };
    }
    if (caught.code === "invalid") {
      // The serializer's messages are English whatever the panel's language,
      // so only which field failed is taken from them.
      const next: FieldErrors = {};
      if (caught.fieldErrors.email) next.email = copy.teamInviteEmailInvalid;
      if (caught.fieldErrors.first_name || caught.fieldErrors.last_name) {
        next.name = format(copy.teamInviteNameTooLong, {
          max: TEAM_NAME_MAX_LENGTH,
        });
      }
      return next.email || next.name ? next : { form: copy.teamInviteError };
    }
    return { form: copy.teamInviteError };
  };

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (submitting) return;

    const trimmedEmail = email.trim();
    const first = firstName.trim();
    const last = lastName.trim();
    const local: FieldErrors = {};
    if (!trimmedEmail) {
      local.email = copy.teamInviteEmailRequired;
    } else if (
      trimmedEmail.length > TEAM_EMAIL_MAX_LENGTH ||
      !EMAIL_PATTERN.test(trimmedEmail)
    ) {
      local.email = copy.teamInviteEmailInvalid;
    }
    if (
      first.length > TEAM_NAME_MAX_LENGTH ||
      last.length > TEAM_NAME_MAX_LENGTH
    ) {
      local.name = format(copy.teamInviteNameTooLong, {
        max: TEAM_NAME_MAX_LENGTH,
      });
    }
    setOutcome(null);
    if (local.email || local.name) {
      setErrors(local);
      if (local.email) emailRef.current?.focus();
      return;
    }

    setSubmitting(true);
    setErrors({});
    try {
      const { member, created } = await inviteTeamMember({
        email: trimmedEmail,
        first_name: first,
        last_name: last,
        role,
      });
      onInvited(member);
      const values = { email: member.email };
      setOutcome(
        !created
          ? {
              tone: "info",
              message: format(copy.teamInviteAlreadyMember, values),
            }
          : member.invitation_sent
            ? { tone: "success", message: format(copy.teamInviteSent, values) }
            : {
                tone: "info",
                message: format(copy.teamInviteSentNoEmail, values),
              },
      );
      reset();
      emailRef.current?.focus();
    } catch (caught) {
      if (
        caught instanceof InstitutionApiError &&
        caught.code === "unauthenticated"
      ) {
        window.location.assign(INSTITUTION_LOGIN_PATH);
        return;
      }
      const next = errorsFor(caught);
      setErrors(next);
      if (next.email) emailRef.current?.focus();
    } finally {
      setSubmitting(false);
    }
  };

  const roleOptions: { id: InstitutionRole; label: string; help: string }[] = [
    {
      id: "member",
      label: copy.teamRoleMember,
      help: copy.teamRoleMemberHelp,
    },
    { id: "admin", label: copy.teamRoleAdmin, help: copy.teamRoleAdminHelp },
  ];

  return (
    <PanelCard strong labelledBy="panel-team-invite">
      <PanelTitle id="panel-team-invite">{copy.teamInviteTitle}</PanelTitle>
      <p className="m-0 text-[14px] leading-[1.5] text-[#3E3A36]">
        {copy.teamInviteIntro}
      </p>

      <form className="flex flex-col gap-4" onSubmit={handleSubmit} noValidate>
        <div className="flex flex-col gap-1.5">
          <label htmlFor={emailId} className="text-[14px] font-bold">
            {copy.teamFieldEmail}
          </label>
          <input
            ref={emailRef}
            id={emailId}
            type="email"
            inputMode="email"
            autoComplete="off"
            spellCheck={false}
            className={FIELD}
            value={email}
            maxLength={TEAM_EMAIL_MAX_LENGTH}
            onChange={(event) => {
              setEmail(event.target.value);
              if (errors.email) setErrors({ ...errors, email: undefined });
            }}
            disabled={submitting}
            required
            aria-invalid={errors.email ? true : undefined}
            aria-describedby={errors.email ? emailErrorId : undefined}
          />
          {errors.email && (
            <span
              id={emailErrorId}
              className="text-[13px] font-semibold text-[#A3262A]"
            >
              {errors.email}
            </span>
          )}
        </div>

        <div className="flex flex-col gap-1.5">
          <div className="flex flex-wrap gap-3">
            <div className="flex min-w-[200px] flex-1 flex-col gap-1.5">
              <label htmlFor={firstNameId} className="text-[14px] font-bold">
                {copy.teamFieldFirstName}{" "}
                <span className="font-normal text-[#5C5752]">
                  {copy.teamFieldOptional}
                </span>
              </label>
              <input
                id={firstNameId}
                type="text"
                autoComplete="off"
                className={FIELD}
                value={firstName}
                maxLength={TEAM_NAME_MAX_LENGTH}
                onChange={(event) => setFirstName(event.target.value)}
                disabled={submitting}
                aria-invalid={errors.name ? true : undefined}
                aria-describedby={errors.name ? nameErrorId : undefined}
              />
            </div>
            <div className="flex min-w-[200px] flex-1 flex-col gap-1.5">
              <label htmlFor={lastNameId} className="text-[14px] font-bold">
                {copy.teamFieldLastName}{" "}
                <span className="font-normal text-[#5C5752]">
                  {copy.teamFieldOptional}
                </span>
              </label>
              <input
                id={lastNameId}
                type="text"
                autoComplete="off"
                className={FIELD}
                value={lastName}
                maxLength={TEAM_NAME_MAX_LENGTH}
                onChange={(event) => setLastName(event.target.value)}
                disabled={submitting}
                aria-invalid={errors.name ? true : undefined}
                aria-describedby={errors.name ? nameErrorId : undefined}
              />
            </div>
          </div>
          {errors.name && (
            <span
              id={nameErrorId}
              className="text-[13px] font-semibold text-[#A3262A]"
            >
              {errors.name}
            </span>
          )}
        </div>

        <fieldset className="m-0 flex flex-col gap-2 border-0 p-0">
          <legend className="mb-1.5 p-0 text-[14px] font-bold">
            {copy.teamFieldRole}
          </legend>
          <div className="flex flex-wrap gap-3">
            {roleOptions.map((option) => {
              const checked = role === option.id;
              return (
                <label
                  key={option.id}
                  className={`flex min-w-[220px] flex-1 cursor-pointer items-start gap-3 rounded-[12px] border-2 px-3.5 py-3 focus-within:outline focus-within:outline-2 focus-within:outline-offset-2 focus-within:outline-[#1B1B1A] ${
                    checked
                      ? "border-[#1B1B1A] bg-[#F1ECE9]"
                      : "border-[#D9D2CC] bg-white"
                  }`}
                >
                  <input
                    type="radio"
                    name={roleName}
                    value={option.id}
                    checked={checked}
                    onChange={() => setRole(option.id)}
                    disabled={submitting}
                    className="mt-1 h-4 w-4 shrink-0 accent-[#1B1B1A]"
                  />
                  <span className="flex flex-col gap-0.5">
                    <span className="text-[14px] font-bold">
                      {option.label}
                    </span>
                    <span className="text-[13px] leading-[1.45] text-[#3E3A36]">
                      {option.help}
                    </span>
                  </span>
                </label>
              );
            })}
          </div>
        </fieldset>

        {errors.form && (
          <p
            role="alert"
            className="m-0 text-[13px] font-semibold text-[#A3262A]"
          >
            {errors.form}
          </p>
        )}
        {/* Always in the document, so the message is announced when it
            arrives rather than when its container does. */}
        <div role="status" aria-live="polite">
          {outcome && (
            <p
              className={`m-0 rounded-[10px] px-3.5 py-2.5 text-[13px] font-semibold leading-[1.45] ${
                outcome.tone === "success"
                  ? "bg-[#E3F8DF] text-[#163A1A]"
                  : "bg-[#F6F2EF] text-[#1B1B1A]"
              }`}
            >
              {outcome.message}
            </p>
          )}
        </div>

        <div className="flex flex-wrap gap-3">
          <PanelButton type="submit" disabled={submitting}>
            {submitting ? copy.teamInviteSubmitting : copy.teamInviteSubmit}
          </PanelButton>
          <PanelButton variant="secondary" onClick={onClose}>
            {outcome ? copy.teamInviteDone : copy.teamInviteCancel}
          </PanelButton>
        </div>
      </form>
    </PanelCard>
  );
}
