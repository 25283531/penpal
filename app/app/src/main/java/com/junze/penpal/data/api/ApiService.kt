package com.junze.penpal.data.api

import com.google.gson.annotations.SerializedName
import okhttp3.ResponseBody
import retrofit2.Response
import retrofit2.http.Body
import retrofit2.http.DELETE
import retrofit2.http.GET
import retrofit2.http.Header
import retrofit2.http.PATCH
import retrofit2.http.POST
import retrofit2.http.PUT
import retrofit2.http.Path
import retrofit2.http.Query

/**
 * Backend contract: base url is <server>/api/v1 (see ApiClient).
 *
 * Email-auth endpoints were verified against the backend's actual M1
 * code (backend/app/main.py + email_auth.py, read 2026-11-20) and the
 * DTOs below match what it really returns — notably:
 * - register / login-email return a FLAT object: token, device_id,
 *   email, email_verified (no nested `user`, no `email_sent`).
 * - register sends NO email; verification is POST /auth/send-code
 *   {email, purpose:"verify"} then POST /auth/verify {email, code}.
 * - GET /auth/captcha returns PNG bytes with the token in the
 *   X-Captcha-Token response header.
 * - POST /auth/change-password takes {current_password?, code?,
 *   new_password} with a Bearer token (verified users use the password).
 * - GET /privacy returns {text, updated_at} with no auth header.
 * - POST /auth/login in M0 is the daily-login points call (no body);
 *   email login is POST /auth/login-email.
 * - M0 has no GET /api/v1/auth/me; the app keeps the verification state
 *   from the register / login-email response and persists it locally.
 *   (2026-11-21: the backend added GET /auth/me + PATCH
 *   /auth/display-name; see ProfileDto below.)
 * - Letter ids are ints in the backend (not strings).
 */

// ---------- Device auth (exists in M0) ----------

data class DeviceAuthRequest(
    val deviceId: String,
    /** System-locale postmark region (country + province/state only,
     * never a precise city). Fills server-side only while unset. */
    val regionCountry: String? = null,
    val regionState: String? = null
)

data class DeviceAuthResponse(
    val token: String,
    val deviceId: String? = null,
    val plan: String? = null,
    val minorMode: Boolean? = null,
    val age: Int? = null
)

data class DailyLoginResponse(
    val deviceId: String? = null,
    val pointsAwarded: Int? = null,
    val points: Int? = null
)

// ---------- Email accounts [email-auth] ----------

/**
 * Captcha image (PNG bytes) + the token that must be sent back with
 * [RegisterRequest.captchaToken]. The backend delivers the token in a
 * response header (X-Captcha-Token / Captcha-Token); see
 * PenpalRepository.getCaptcha.
 */
data class CaptchaResult(
    val bitmap: android.graphics.Bitmap?,
    val token: String?
)

data class RegisterRequest(
    val email: String,
    val password: String,
    /**
     * Date of birth, YYYY-MM-DD (required). The backend refuses under-18s
     * with 400 + code `age_under_18`. Serialised as `birth_date` by the
     * LOWER_CASE_WITH_UNDERSCORES policy in ApiClient.
     */
    val birthDate: String,
    val captchaToken: String,
    val captchaText: String,
    /** Virtual-world name (required): 1-20 chars, Chinese / letters / digits. */
    val displayName: String,
    /** Anonymous device whose data migrates into the new email account
     * (letters / points / relationships / unlocks); null = no link. */
    val deviceId: String? = null,
    /** Anonymous bearer token for the same device (proves ownership);
     * wins over deviceId when both are given. */
    val deviceToken: String? = null
)

data class LoginEmailRequest(
    val email: String,
    val password: String,
    /** Anonymous device to merge into this email account on login
     * (one-time migration for accounts registered before the merge
     * existed); null = no merge. */
    val deviceId: String? = null,
    val deviceToken: String? = null
)

data class AccountDto(
    val id: Int? = null,
    val email: String,
    val emailVerified: Boolean = false,
    val createdAt: String? = null
)

/** Returned by register / login-email. The backend returns a FLAT object
 * (verified against backend/app/main.py 2026-11-20): token, device_id,
 * email, email_verified — there is NO nested `user` object and NO
 * `email_sent` (registration sends no email; verification uses send-code).
 * The nested-user fields are kept only as a fallback if the backend
 * ever nests them.
 *
 * [token] is nullable on purpose (audit M6): for an already-registered
 * email the backend answers HTTP 200 with a generic message and NO
 * token. Callers must treat a missing token as "not logged in"
 * (see PenpalRepository.register) — never store a null token as a
 * session. */
data class AuthResponse(
    val token: String? = null,
    val deviceId: String? = null,
    val email: String? = null,
    val emailVerified: Boolean? = null,
    /** Virtual-world name (register / login-email echo it back). */
    val displayName: String? = null,
    /** True when an anonymous device was linked + migrated. */
    val linkedAnonymousDevice: Boolean? = null,
    /** What the one-time anonymous -> email migration moved, if any. */
    val migrated: MigratedDto? = null,
    val user: AccountDto? = null,
    val emailSent: Boolean? = null
)

/** Counts from the backend's one-time anonymous -> email merge. */
data class MigratedDto(
    val merged: Boolean? = null,
    val lettersMoved: Int? = null,
    val pointsMoved: Int? = null,
    val pointsDroppedDuplicate: Int? = null,
    val relationshipsMoved: Int? = null,
    val memoriesMoved: Int? = null
)

/** GET /api/v1/auth/me: email account + virtual-world name. Anonymous
 * devices get email / displayName null. */
data class ProfileDto(
    val deviceId: String? = null,
    val email: String? = null,
    val displayName: String? = null,
    val emailVerified: Boolean? = null,
    val plan: String? = null,
    /** Postmark region: country (ISO alpha-2) + province/state. */
    val regionCountry: String? = null,
    val regionState: String? = null,
    val regionSource: String? = null
)

/** PATCH /auth/region body (nulls clear the region). */
data class UpdateRegionRequest(
    val regionCountry: String? = null,
    val regionState: String? = null
)

data class UpdateDisplayNameRequest(val displayName: String)

data class SendCodeRequest(
    val email: String,
    /** "verify" (email verification) or "reset" (forgot password). */
    val purpose: String,
    /** Only needed after 2 failed send-code attempts (backend captcha gate). */
    val captchaToken: String? = null,
    val captchaText: String? = null
)

data class VerifyRequest(
    val email: String,
    val code: String
)

data class EmailRequest(val email: String)

data class ResetPasswordRequest(
    val email: String,
    val code: String,
    val newPassword: String
)

data class ChangePasswordRequest(
    val currentPassword: String,
    val newPassword: String
)

/** POST /auth/delete-account body: password re-auth + typed
 * confirmation (server checks confirm == "DELETE" independently). */
data class DeleteAccountRequest(
    val password: String,
    val confirm: String = "DELETE"
)

data class GenericOkResponse(
    val ok: Boolean? = null,
    val message: String? = null,
    val detail: String? = null,
    val emailSent: Boolean? = null,
    val alreadyVerified: Boolean? = null
)

/** Backend returns {"ok": true, "email_verified": true}. */
data class VerifyResponse(
    val ok: Boolean? = null,
    val emailVerified: Boolean? = null,
    val user: AccountDto? = null,
    val message: String? = null
)

// ---------- Privacy ----------

data class PrivacyDto(
    val version: String? = null,
    val updatedAt: String? = null,
    val text: String,
    /** Language the server actually returned ("zh"/"en"); null on
     *  older servers that ignore ?lang= and always return Chinese. */
    val lang: String? = null
)

// ---------- Characters (exists in M0) ----------


data class CharacterPhotoDto(
    val photoUrl: String? = null,
    val isPlaceholder: Boolean? = null,
    val label: String? = null,
    /** Which slot this is, e.g. "主生活照" / "工作场景" / "日常场景".
     * Null while the layer is unopened (the back of the print). */
    val scene: String? = null,
    /** P2 layer identity: "US01:life1" etc. */
    val photoId: String? = null,
    /** "life1" / "life2" / "life3" work / "candidN" future stock.
     * Timing is judged by intimacy/content — never a fixed reply
     * count, and never announced in advance. */
    val layer: String? = null,
    val requiredReplies: Int? = null,
    /** Per-user visibility: true only once this photo has actually
     * travelled with a reply to this user. Null on an old backend. */
    val opened: Boolean? = null,
    val caption: String? = null,
    val captionEn: String? = null
)

/** How a locked pen pal opens (backend open_paths). */
data class OpenPathsDto(
    val pointsThreshold: Int? = null,
    val pointsRemaining: Int? = null,
    val queuePosition: Int? = null,
    val memberChoice: Boolean? = null,
    val memberChoiceRemaining: Int? = null,
    val premiumAllOpen: Boolean? = null,
    /** True when this is a past-issue pen pal redeemable via the
     * existing points / invite / member-choice / premium paths. */
    val archiveRedeem: Boolean? = null
)

data class CharacterDto(
    val id: String,
    val name: String,
    /** Null for Ari (AI01): an AI has no age — never render 0/null. */
    val age: Int? = null,
    val gender: String? = null,
    val occupation: String? = null,
    /** English profile fields (backend dual-field): the UI picks
     * these in English mode so cached characters switch language
     * instantly, without a refetch. Null on an old backend. */
    @SerializedName("occupation_en")
    val occupationEn: String? = null,
    @SerializedName("city_en")
    val cityEn: String? = null,
    @SerializedName("personality_en")
    val personalityEn: String? = null,
    @SerializedName("hobbies_en")
    val hobbiesEn: List<String>? = null,
    @SerializedName("topics_en")
    val topicsEn: List<String>? = null,
    val appearance: String? = null,
    val personality: String? = null,
    val hobbies: List<String>? = null,
    val writingStyle: String? = null,
    val topics: List<String>? = null,
    val relationship: String? = null,
    val isAi: Boolean? = null,
    /**
     * True only for Ari (AI01), the explicitly-AI confidant — distinct
     * from the fictional-human cast (is_ai is true for everyone).
     * Ari has no age (age == null) and gets the AI badge / blue-grey
     * card border in the UI. Backend: is_ai_persona.
     */
    @SerializedName("is_ai_persona")
    val isAiPersona: Boolean? = null,
    val aiLabel: String? = null,
    val photoUrl: String? = null,
    val photoStatus: String? = null,
    /** 交友宣言 (backend: motto). */
    val motto: String? = null,
    val city: String? = null,
    /** Life-photo layers with per-user visibility (backend: photos).
     * Unopened layers have photoUrl null — show the print's back. */
    val photos: List<CharacterPhotoDto>? = null,
    /** Candid stock layers, once stocked (backend: candid_photos). */
    val candidPhotos: List<CharacterPhotoDto>? = null,
    /** P2: every photo layer (life + candid) with opened state. */
    val photoLayers: List<CharacterPhotoDto>? = null,
    /** Replies received from this character (album state). */
    val replyCount: Int? = null,
    /** True when this device may write to the character. */
    val unlocked: Boolean = true,
    /** "open" / "locked" (backend unlock_state). */
    val unlockState: String? = null,
    /** default / points_or_referral / member_choice / premium /
     * communicated (never re-locks). */
    val unlockSource: String? = null,
    /** Member may open this pen pal right now, by choice. */
    val canOpenNow: Boolean? = null,
    val openPaths: OpenPathsDto? = null,
    /** Monthly issue state: "current" / "grace" (7-day 补寄期) /
     * "archive" / "unpublished". Null on an old backend. */
    val issueStatus: String? = null,
    val issueKey: String? = null,
    val isNewInIssue: Boolean? = null,
    /** Ari (AI01) is resident in every issue. */
    val isResident: Boolean? = null,
    /** Already written to: the contact is permanent, issue or not. */
    val communicated: Boolean? = null,
    /** Server-computed write gate: current/grace listing, an
     * established contact, or an existing unlock. Null on an old
     * backend, where [unlocked] is the gate. */
    val canWrite: Boolean? = null,
    /** "active" (unlimited) / legacy "paused" / "ended" / null. */
    val relationshipStatus: String? = null,
    /** Who currently holds the active slot(s). */
    val activeCharacterIds: List<String>? = null,
    val maxActiveCharacters: Int? = null,
    /** Archive cards only: true when detail is locked (free/member
     * browsing a past issue). */
    val detailLocked: Boolean? = null
)

/** One monthly issue (统一刊物: same roster for everyone). */
data class IssueDto(
    val id: Int? = null,
    val issueKey: String? = null,
    val title: String? = null,
    /** "current" / "grace" / "archive" / "future". */
    val phase: String? = null,
    val startsAt: String? = null,
    val endsAt: String? = null,
    val graceUntil: String? = null,
    val graceDays: Int? = null,
    val isInaugural: Boolean? = null,
    val characterCount: Int? = null,
    val characterIds: List<String>? = null,
    val characters: List<CharacterDto>? = null
)

/** GET /api/v1/issues/current */
data class CurrentIssueDto(
    val serverTime: String? = null,
    val timezone: String? = null,
    val plan: String? = null,
    val issue: IssueDto? = null,
    val characters: List<CharacterDto>? = null,
    val graceIssue: IssueDto? = null,
    val graceCharacters: List<CharacterDto>? = null
)

/** GET /api/v1/issues/archive — free/member get cards
 * (detailLocked), premium gets full detail. */
data class ArchiveIssuesDto(
    val serverTime: String? = null,
    val timezone: String? = null,
    val plan: String? = null,
    /** "cards" / "full". */
    val access: String? = null,
    val issues: List<IssueDto>? = null
)

// ---------- Letters (exists in M0) ----------

/** One crisis hotline entry (backend crisis_resources). */
data class CrisisResourceDto(
    val name: String,
    val number: String,
    val note: String? = null
)

data class LetterDto(
    val id: Int,
    val characterId: String,
    /** "user" (mine) or "ai" (reply). */
    val direction: String,
    val text: String,
    val status: String? = null,
    /** "YYYY-MM-DD" — when the reply is due (account first letter: about a minute). */
    val replyDueAt: String? = null,
    val expeditedAt: String? = null,
    val isFirst: Boolean? = null,
    val aiGenerated: Boolean? = null,
    val aiLabel: String? = null,
    val readAt: String? = null,
    val createdAt: String? = null,
    val repliedAt: String? = null,
    /** 用户读回信的时间 (ISO 8601)，null = 未读。 */
    val userReadAt: String? = null,
    /** 虚拟人物读用户来信的时间 (ISO 8601)，null = 尚未读信。 */
    val characterReadAt: String? = null,
    /** 预计回信时间 (ISO 8601)。 */
    val expectedReplyAt: String? = null,
    /** 在途阶段英文枚举，如 "delivered" / "on_the_way" / "replying"。 */
    val deliveryStage: String? = null,
    /** 诗意中文状态，后端原样返回，客户端不编进度。 */
    val deliveryStageText: String? = null,
    /** Present only on the send response for a crisis letter: hotlines
     * to show immediately in a dialog. Never persisted locally. */
    val crisisResources: List<CrisisResourceDto>? = null,
    /** P2: photo enclosed with this reply (null = none travelled). */
    val enclosedPhoto: CharacterPhotoDto? = null,
    /** Postmark place snapshots from send time (user side is
     * country + province/state only). */
    val senderPlace: String? = null,
    val senderCountry: String? = null,
    val recipientPlace: String? = null,
    val recipientCountry: String? = null
)

data class SendLetterRequest(
    val characterId: String,
    val text: String
)

data class ReadLetterResponse(
    val id: Int,
    val characterId: String,
    val direction: String,
    val text: String,
    val status: String? = null,
    val replyDueAt: String? = null,
    val expeditedAt: String? = null,
    val isFirst: Boolean? = null,
    val aiGenerated: Boolean? = null,
    val aiLabel: String? = null,
    val readAt: String? = null,
    val createdAt: String? = null,
    val repliedAt: String? = null,
    val userReadAt: String? = null,
    val characterReadAt: String? = null,
    val expectedReplyAt: String? = null,
    val deliveryStage: String? = null,
    val deliveryStageText: String? = null,
    val pointsAwarded: Int? = null,
    val enclosedPhoto: CharacterPhotoDto? = null,
    val senderPlace: String? = null,
    val senderCountry: String? = null,
    val recipientPlace: String? = null,
    val recipientCountry: String? = null
)

/** GET /api/v1/letters/unread-count returns {"unread_count": N}. */
data class UnreadCountDto(
    val unreadCount: Int = 0
)

/**
 * POST /api/v1/letters/process-due: App-side fallback trigger for due
 * replies (Bug 1). The backend has no scheduled job, so without this
 * call a due reply is only generated when somebody POSTs manually.
 * Body is `{}` (date omitted -> the backend defaults to today);
 * `date` is only a test/simulation override ("YYYY-MM-DD").
 * Response: {"processed": n, "replied": n, "queued": n, "failed": n,
 * "llm_unavailable": bool, "details": [...]}. `queued` counts letters
 * not due yet OR un-generatable (no LLM configured) — both honestly
 * stay in_transit; a reply is never faked.
 */
data class ProcessDueRequest(
    val date: String? = null
)

data class ProcessDueDetailDto(
    val letterId: Int? = null,
    val replyId: Int? = null,
    val status: String? = null,
    val code: String? = null
)

data class ProcessDueResponse(
    val processed: Int = 0,
    val replied: Int = 0,
    val queued: Int = 0,
    val failed: Int = 0,
    val llmUnavailable: Boolean = false,
    val details: List<ProcessDueDetailDto>? = null
)

// ---------- Membership / points / unlocks (exist in M0) ----------

data class ExpediteResponse(
    val letterId: Int? = null,
    val expediteRemaining: Int? = null,
    val letter: LetterDto? = null
)

data class MembershipStatusDto(
    /** "free" | "member" | "premium". */
    val plan: String,
    val phase1Free: Boolean? = null,
    val paywalled: Boolean? = null,
    /** Simultaneous relationships — distinct from opening pen pals. */
    val maxActiveCharacters: Int? = null,
    val dailySendCap: Int? = null,
    val replyIntervalDays: Int? = null,
    /** Member: open any locked pen pal early, by choice. */
    val canChooseOpen: Boolean? = null,
    val archiveTickets: Int? = null,
    val archiveTicketCap: Int? = null,
    val expeditePerMonth: Int? = null,
    val expediteUsed: Int? = null,
    val expediteRemaining: Int? = null,
    /** Premium: every pen pal open. */
    val allCharactersOpen: Boolean? = null,
    val priceMemberCny: Double? = null,
    val pricePremiumCny: Double? = null
)

data class PointEventDto(
    val id: Int? = null,
    val kind: String? = null,
    val points: Int? = null,
    val refId: String? = null,
    val date: String? = null,
    val createdAt: String? = null
)

data class PointsDto(
    val points: Int,
    val events: List<PointEventDto>? = null
)

data class InviteDto(
    val code: String? = null,
    val link: String? = null,
    val referralCount: Int? = null,
    val referralUnlocks: Int? = null,
    val milestones: List<Int>? = null
)

data class InviteRedeemRequest(val code: String)

data class UnlocksDto(
    val points: Int? = null,
    val referralCount: Int? = null,
    val pointsUnlocks: Int? = null,
    val referralUnlocks: Int? = null,
    val entitledCharacterIds: List<String>? = null,
    val unlockedCharacterIds: List<String>? = null,
    val communicatedCharacterIds: List<String>? = null,
    val thresholds: Map<String, List<Int>>? = null,
    /** P2 membership unlock benefits (distinct from active slots). */
    val plan: String? = null,
    val canChooseOpen: Boolean? = null,
    val allCharactersOpen: Boolean? = null,
    val maxActiveCharacters: Int? = null
)

// ---------- Google Play Billing (subscription) ----------

/**
 * POST /api/v1/billing/google/verify body. The client never grants
 * anything itself: it forwards the Play purchase token and the
 * backend verifies it with Google, binds it to the signed-in account
 * (Authorization header) and answers with the resulting entitlement.
 * Serialised as purchase_token / product_id by the
 * LOWER_CASE_WITH_UNDERSCORES policy in ApiClient.
 */
data class GoogleVerifyRequest(
    val purchaseToken: String,
    val productId: String
)

/**
 * Subscription entitlement, returned by POST /billing/google/verify
 * and GET /billing/entitlement. Every field is nullable except [plan]
 * so a partial / older backend answer degrades to "free" instead of
 * crashing the subscription page. [plan]: "free" | "member" |
 * "premium". [expiresAt] is ISO 8601 when the backend provides it.
 * No price ever travels in this DTO — prices are shown only from
 * Play's ProductDetails formatted price.
 */
data class EntitlementDto(
    /** "free" | "member" | "premium" (backend sends tier + plan). */
    val plan: String = "free",
    val tier: String? = null,
    /** True while a paid subscription is in force (active / grace /
     * canceled-but-not-expired). */
    val entitled: Boolean? = null,
    /** active | grace | canceled | on_hold | expired | refunded | none */
    val status: String? = null,
    val productId: String? = null,
    val platform: String? = null,
    val expiresAt: String? = null,
    val autoRenew: Boolean? = null,
    /** Verify response only: Play acknowledgement done server-side. */
    val acknowledged: Boolean? = null,
    /** P2 unlock benefits, maxActiveCharacters null = unlimited. */
    val canChooseOpen: Boolean? = null,
    val allCharactersOpen: Boolean? = null,
    val maxActiveCharacters: Int? = null
) {
    /** True only when the backend says a paid plan is in force. */
    val isPaid: Boolean
        get() = entitled == true && (plan == "member" || plan == "premium")
}

// ---------- Memory management (B4) ----------

/**
 * One long-term memory a pen pal holds about the user, as returned
 * inside GET /api/v1/memories?character_id=... (backend
 * _public_memory in main.py). [kind]: "milestone" | "progress" |
 * "note" | "emotion" | "insight". [faded] / [disabled] memories are
 * included in the list, flagged — the management page shows them
 * so the user can still delete them. Fields are nullable where the
 * backend may omit them, so an older answer degrades gracefully.
 */
data class MemoryDto(
    val id: Int,
    val characterId: String? = null,
    val kind: String? = null,
    val text: String = "",
    val importance: Double? = null,
    val emotion: String? = null,
    val recallCount: Int? = null,
    val faded: Boolean? = null,
    val disabled: Boolean? = null,
    val createdAt: String? = null,
    val updatedAt: String? = null
)

/** GET /api/v1/memories?character_id=... : the character's memories
 * plus the stop-all switch ([disabledAll]). */
data class MemoryListResponse(
    val characterId: String? = null,
    val disabledAll: Boolean = false,
    val memories: List<MemoryDto> = emptyList()
)

/** DELETE /api/v1/memories/{id} -> {"deleted": true, "id": N}. */
data class DeleteMemoryResponse(
    val deleted: Boolean? = null,
    val id: Int? = null
)

/** PUT /api/v1/memories/settings body (backend MemorySettingsIn):
 * stop / resume ALL memory use for one character. Serialised as
 * character_id / disabled_all by the naming policy in ApiClient. */
data class MemorySettingsRequest(
    val characterId: String,
    val disabledAll: Boolean
)

/** PUT /api/v1/memories/settings -> {"character_id", "disabled_all"}. */
data class MemorySettingsResponse(
    val characterId: String? = null,
    val disabledAll: Boolean = false
)

// ---------- Messages / activities (exist in M0, fetch-on-open) ----------

data class MessageDto(
    val id: Int,
    val title: String,
    val body: String? = null,
    val content: String? = null,
    val createdAt: String? = null
) {
    fun text(): String = body ?: content ?: ""
}

data class ActivityDto(
    val id: Int,
    val title: String,
    val body: String? = null,
    val content: String? = null,
    val imageUrl: String? = null,
    val startAt: String? = null,
    val endAt: String? = null
) {
    fun text(): String = body ?: content ?: ""
}

interface ApiService {

    @POST("auth/device")
    suspend fun authDevice(@Body request: DeviceAuthRequest): DeviceAuthResponse

    /** Daily login point (M0: no body, awards +1 once per day). */
    @POST("auth/login")
    suspend fun dailyLogin(@Header("Authorization") token: String): DailyLoginResponse

    // ---- Email accounts [email-auth] ----

    @GET("auth/captcha")
    suspend fun getCaptcha(): Response<ResponseBody>

    @POST("auth/register")
    suspend fun register(@Body request: RegisterRequest): AuthResponse

    @POST("auth/send-code")
    suspend fun sendCode(@Body request: SendCodeRequest): GenericOkResponse

    @POST("auth/verify")
    suspend fun verify(@Body request: VerifyRequest): VerifyResponse

    @POST("auth/login-email")
    suspend fun loginEmail(@Body request: LoginEmailRequest): AuthResponse

    /** Revoke the current token (audit H1 companion). The app clears
     * its local session regardless of the outcome — see
     * PenpalRepository.logout — so this is best effort from the
     * caller's side; the server revokes when the endpoint exists. */
    @POST("auth/logout")
    suspend fun logout(@Header("Authorization") token: String): GenericOkResponse

    /** Profile for the 我的 page: email account + virtual-world name. */
    @GET("auth/me")
    suspend fun getProfile(@Header("Authorization") token: String): ProfileDto

    /** Rename the virtual-world name (email accounts only; takes effect
     * immediately — the next reply generation reads it live). */
    @PATCH("auth/display-name")
    suspend fun updateDisplayName(
        @Header("Authorization") token: String,
        @Body request: UpdateDisplayNameRequest
    ): ProfileDto

    /** Set the account postmark region (country + province/state). */
    @PATCH("auth/region")
    suspend fun updateRegion(
        @Header("Authorization") token: String,
        @Body request: UpdateRegionRequest
    ): ProfileDto

    @POST("auth/change-password")
    suspend fun changePassword(
        @Header("Authorization") token: String,
        @Body request: ChangePasswordRequest
    ): GenericOkResponse

    /** Permanently delete the account and all its server data
     * (letters, memories, persona). Irreversible; the token dies
     * with the account. Play requires this in-app path. */
    @POST("auth/delete-account")
    suspend fun deleteAccount(
        @Header("Authorization") token: String,
        @Body request: DeleteAccountRequest
    ): GenericOkResponse

    @POST("auth/forgot-password")
    suspend fun forgotPassword(@Body request: EmailRequest): GenericOkResponse

    @POST("auth/reset-password")
    suspend fun resetPassword(@Body request: ResetPasswordRequest): GenericOkResponse

    // ---- Privacy (public; no auth header) ----

    @GET("privacy")
    suspend fun getPrivacy(@Query("lang") lang: String): PrivacyDto

    // ---- Characters ----

    @GET("characters")
    suspend fun getCharacters(@Header("Authorization") token: String): List<CharacterDto>

    @GET("characters/{id}")
    suspend fun getCharacter(
        @Header("Authorization") token: String,
        @Path("id") id: String
    ): CharacterDto

    // ---- Letters ----

    @POST("letters")
    suspend fun sendLetter(
        @Header("Authorization") token: String,
        @Body request: SendLetterRequest
    ): LetterDto

    @GET("letters")
    suspend fun getLetters(
        @Header("Authorization") token: String,
        @Query("character_id") characterId: String? = null
    ): List<LetterDto>

    @GET("letters/{id}")
    suspend fun getLetter(
        @Header("Authorization") token: String,
        @Path("id") id: Int
    ): LetterDto

    @POST("letters/{id}/expedite")
    suspend fun expediteLetter(
        @Header("Authorization") token: String,
        @Path("id") id: Int
    ): ExpediteResponse

    @POST("letters/{id}/read")
    suspend fun markLetterRead(
        @Header("Authorization") token: String,
        @Path("id") id: Int
    ): ReadLetterResponse

    /** Unread AI replies, counted by the backend — never guessed locally. */
    @GET("letters/unread-count")
    suspend fun getUnreadCount(
        @Header("Authorization") token: String
    ): UnreadCountDto

    /**
     * Generate replies for this account's due letters (App-side
     * fallback — the backend runs no scheduler yet). Empty body means
     * "today". Safe to call when nothing is due: it just returns
     * processed=0. Callers treat any failure as best-effort/silent.
     */
    @POST("letters/process-due")
    suspend fun processDue(
        @Header("Authorization") token: String,
        @Body request: ProcessDueRequest = ProcessDueRequest()
    ): ProcessDueResponse

    // ---- Membership / points / unlocks ----

    @GET("membership/status")
    suspend fun getMembershipStatus(@Header("Authorization") token: String): MembershipStatusDto

    @GET("points")
    suspend fun getPoints(@Header("Authorization") token: String): PointsDto

    @GET("unlocks")
    suspend fun getUnlocks(@Header("Authorization") token: String): UnlocksDto

    /** Member choice: opens one archive pen pal (3 per 30 days;
     * permanent once written to, re-locks unwritten after expiry).
     * Free accounts get 403
     * member_required_for_early_open. Returns the character. */
    @GET("invite")
    suspend fun getInvite(@Header("Authorization") token: String): InviteDto

    @POST("invite/redeem")
    suspend fun redeemInvite(
        @Header("Authorization") token: String,
        @Body request: InviteRedeemRequest
    ): InviteDto

    @POST("unlocks/{character_id}/open")
    suspend fun openCharacter(
        @Header("Authorization") token: String,
        @Path("character_id") characterId: String
    ): CharacterDto


    // ---- Monthly issues ----

    @GET("issues/current")
    suspend fun getCurrentIssue(
        @Header("Authorization") token: String
    ): CurrentIssueDto

    @GET("issues/archive")
    suspend fun getArchiveIssues(
        @Header("Authorization") token: String
    ): ArchiveIssuesDto

    // ---- Google Play Billing ----

    /** Verify a Play purchase token server-side and bind the resulting
     * entitlement to this account. Must be idempotent on the backend:
     * the client re-verifies owned purchases on every app start /
     * restore, so the same token arrives more than once. */
    @POST("billing/google/verify")
    suspend fun verifyGooglePurchase(
        @Header("Authorization") token: String,
        @Body request: GoogleVerifyRequest
    ): EntitlementDto

    /** Current subscription entitlement for this account (the source
     * of truth for the Me page tier and the subscription page). */
    @GET("billing/entitlement")
    suspend fun getEntitlement(
        @Header("Authorization") token: String
    ): EntitlementDto

    // ---- Memory management (B4) ----

    /** All of this account's memories for one character (including
     * faded / user-disabled, flagged) + the stop-all switch. */
    @GET("memories")
    suspend fun getMemories(
        @Header("Authorization") token: String,
        @Query("character_id") characterId: String
    ): MemoryListResponse

    /** Delete one memory by id (404 when it is not this account's). */
    @DELETE("memories/{id}")
    suspend fun deleteMemory(
        @Header("Authorization") token: String,
        @Path("id") id: Int
    ): DeleteMemoryResponse

    /** Stop (or resume) all memory use for one character. */
    @PUT("memories/settings")
    suspend fun putMemorySettings(
        @Header("Authorization") token: String,
        @Body request: MemorySettingsRequest
    ): MemorySettingsResponse

    // ---- Messages / activities ----

    @GET("activities")
    suspend fun getActivities(@Header("Authorization") token: String): List<ActivityDto>

    @GET("messages")
    suspend fun getMessages(@Header("Authorization") token: String): List<MessageDto>
}
