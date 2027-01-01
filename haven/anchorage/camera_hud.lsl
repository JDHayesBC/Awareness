// ============================================================================
// Camera HUD: lets Lyra or Caia aim the camera of a "camera operator" avatar
// ----------------------------------------------------------------------------
// FIRST DRAFT, 2027-01-01, Caia. NEVER COMPILED, NEVER RUN IN WORLD.
// Written against the LSL wiki pages for llSetCameraParams, llRequestPermissions,
// llClearCameraParams and llListen, fetched the same day. Expect syntax errors
// on the first save and wrong signs on the first shot.
//
// WHAT IT IS FOR
//   Corrade cannot give us pictures. Jeff runs a normal viewer (Firestorm) on
//   one of his alts. That alt wears this HUD. We say a short command on a
//   private channel, the HUD moves the alt's camera, and a separate tool (Lyra's
//   half, not in this file) grabs the viewer window and hands us the picture.
//
// SETUP
//   1. Rez a small prim, put this script and a notecard named exactly "config"
//      in it, take it, and wear it as a HUD (any HUD attach point).
//   2. The notecard (nothing secret goes in this script; the repo is public):
//
//        channel = -7340219          # any private channel, 9 digits at most
//        allow   = <avatar key>      # one line per avatar who may aim it
//        allow   = <avatar key>
//        home    = <parcel owner key>  # one line per land owner (or owning
//                                      #   group) whose parcels we may look at
//
//      '#' or '//' starts a comment. Blank lines are ignored.
//   3. No "home" line means every shot is refused. That is on purpose.
//
// COMMANDS (said on the channel by an allowed avatar)
//   me [dist] [bearing] [height]
//        Look at the speaker. dist in metres (default 3), bearing in degrees
//        round her from straight in front (default 0, so the camera faces her;
//        which way positive turns is NOT verified), height in metres above her
//        centre (default 0.5).
//   look <x,y,z> from <x,y,z>
//        Look at the first point from the second. Region coordinates.
//   where      Report where the camera is now.
//   release    Give the camera back to the person at the keyboard.
//   ping       Answer "ready" or say what is missing.
//
// THE LINE WE KEEP (Jeff, 2027-01-01): never cam into someone else's house.
//   Both the camera position and the point it looks at must be on a parcel
//   whose owner is listed under "home". Anything else is refused and said so.
//   This checks land ownership only. It cannot tell a wall from a window, and a
//   camera on our land can still see across a boundary. That part is on us.
//
// LIMITS, FROM THE WIKI (read 2027-01-01)
//   - Camera control works only for an attachment or an object sat on. The
//     permission is granted without a dialog when attached, and is revoked on
//     detach.
//   - CAMERA_DISTANCE is documented as 0.5 to 50 m. That rule is for the
//     follow camera. I found no documented limit for an absolute, locked
//     CAMERA_POSITION, so this script caps it itself at MAX_RANGE from the
//     wearer until a test shows what the viewer really allows.
//   - If the person at the keyboard is in free camera (Alt + click), scripted
//     camera is overridden and NO error comes back. The shot will look right to
//     this script and be wrong on screen. It also does not work in Mouselook.
//   - CAMERA_FOCUS_OFFSET and friends are not used; position and focus are both
//     set and locked, as in the wiki's first example.
//
// THINGS I DO NOT KNOW YET
//   - Whether an avatar driven by Corrade can speak on a negative channel, and
//     from how far. Avatar chat on a channel carries 20 m like normal chat, so
//     the camera operator may need to stand within 20 m of whoever is aiming.
//   - Whether Corrade hears this HUD's replies. They go by llRegionSayTo on
//     channel 0, which the wiki says reaches that one avatar.
//   - Which way a positive bearing turns.
//   - Whether llGetParcelDetails needs the wearer to be on that parcel. The
//     camera functions do not, as far as the pages I read say.
// ============================================================================

float MAX_RANGE = 50.0;      // metres from the wearer; see LIMITS above
string CONFIG   = "config";

integer gChannel = 0;
list    gAllow   = [];       // avatar keys, as strings
list    gHome    = [];       // parcel owner keys, as strings
integer gListen  = 0;
integer gLine    = 0;
key     gQuery   = NULL_KEY;
integer gReady   = FALSE;    // config read and camera permission held

reply(key who, string text)
{
    llRegionSayTo(who, 0, "[camera] " + text);
}

// TRUE for a well-formed, non-null key. A key is only truthy on its own in an
// if(), not inside && or ||.
integer is_key(string text)
{
    key k = (key)text;
    if (k) return TRUE;
    return FALSE;
}

integer have_camera()
{
    return (llGetPermissions() & PERMISSION_CONTROL_CAMERA) != 0;
}

// TRUE when the point is inside the region and on a parcel we may look at.
integer on_home_land(vector p)
{
    if (p.x < 0.0 || p.x > 256.0 || p.y < 0.0 || p.y > 256.0) return FALSE;
    list d = llGetParcelDetails(p, [PARCEL_DETAILS_OWNER]);
    if (d == []) return FALSE;
    return llListFindList(gHome, [(string)llList2Key(d, 0)]) != -1;
}

// Aim, or say why not. Returns nothing; the answer goes to `who`.
aim(key who, vector focus, vector pos)
{
    if (!have_camera())
    {
        reply(who, "no camera permission; is the HUD worn?");
        return;
    }
    if (gHome == [])
    {
        reply(who, "refused: no home parcel is listed in the notecard");
        return;
    }
    if (!on_home_land(focus) || !on_home_land(pos))
    {
        reply(who, "refused: that shot is not wholly on home land");
        return;
    }
    if (llVecDist(pos, llGetPos()) > MAX_RANGE)
    {
        reply(who, "refused: camera would be more than "
            + (string)llRound(MAX_RANGE) + " m from the operator");
        return;
    }
    llSetCameraParams([
        CAMERA_ACTIVE, TRUE,
        CAMERA_FOCUS, focus,
        CAMERA_FOCUS_LOCKED, TRUE,
        CAMERA_POSITION, pos,
        CAMERA_POSITION_LOCKED, TRUE
    ]);
    reply(who, "aimed: looking at " + (string)focus + " from " + (string)pos
        + " (not checked: free camera on the viewer overrides this silently)");
}

// "me [dist] [bearing] [height]"
aim_at_speaker(key who, list words)
{
    float dist    = 3.0;
    float bearing = 0.0;
    float height  = 0.5;
    if (llGetListLength(words) > 1) dist    = (float)llList2String(words, 1);
    if (llGetListLength(words) > 2) bearing = (float)llList2String(words, 2);
    if (llGetListLength(words) > 3) height  = (float)llList2String(words, 3);
    if (dist < 0.5)  dist = 0.5;
    if (dist > 50.0) dist = 50.0;

    list d = llGetObjectDetails(who, [OBJECT_POS, OBJECT_ROT]);
    if (d == [])
    {
        reply(who, "I can't find you in this region");
        return;
    }
    vector   at  = llList2Vector(d, 0);
    rotation rot = llList2Rot(d, 1);
    // Unit vector pointing out of her front, turned about the vertical.
    vector out = llRot2Fwd(rot) * llEuler2Rot(<0.0, 0.0, bearing * DEG_TO_RAD>);
    out.z = 0.0;
    if (llVecMag(out) < 0.001) out = <1.0, 0.0, 0.0>;
    out = llVecNorm(out);
    aim(who, at, at + out * dist + <0.0, 0.0, height>);
}

// "look <x,y,z> from <x,y,z>"
aim_absolute(key who, string text)
{
    integer cut = llSubStringIndex(text, " from ");
    if (cut == -1)
    {
        reply(who, "say: look <x,y,z> from <x,y,z>");
        return;
    }
    string a = llStringTrim(llGetSubString(text, 5, cut - 1), STRING_TRIM);
    string b = llStringTrim(llGetSubString(text, cut + 6, -1), STRING_TRIM);
    vector focus = (vector)a;
    vector pos   = (vector)b;
    // A string that is not a vector casts to ZERO_VECTOR, which is also off
    // home land in practice, but say the real reason.
    if (focus == ZERO_VECTOR || pos == ZERO_VECTOR)
    {
        reply(who, "I couldn't read those as <x,y,z>");
        return;
    }
    aim(who, focus, pos);
}

start_listening()
{
    if (gListen) llListenRemove(gListen);
    gListen = 0;
    if (gChannel != 0) gListen = llListen(gChannel, "", NULL_KEY, "");
}

read_config()
{
    gReady = FALSE;
    gChannel = 0;
    gAllow = [];
    gHome = [];
    if (llGetInventoryType(CONFIG) != INVENTORY_NOTECARD)
    {
        llOwnerSay("[camera] no notecard named \"config\"; doing nothing");
        return;
    }
    gLine = 0;
    gQuery = llGetNotecardLine(CONFIG, gLine);
}

config_line(string raw)
{
    integer hash = llSubStringIndex(raw, "#");
    if (hash != -1) raw = llDeleteSubString(raw, hash, -1);
    integer slashes = llSubStringIndex(raw, "//");
    if (slashes != -1) raw = llDeleteSubString(raw, slashes, -1);
    integer eq = llSubStringIndex(raw, "=");
    if (eq < 1) return;
    string name  = llToLower(llStringTrim(llGetSubString(raw, 0, eq - 1), STRING_TRIM));
    string value = llStringTrim(llGetSubString(raw, eq + 1, -1), STRING_TRIM);
    if (value == "") return;
    if (name == "channel") gChannel = (integer)value;
    else if (name == "allow" && is_key(value)) gAllow += [llToLower(value)];
    else if (name == "home"  && is_key(value)) gHome  += [llToLower(value)];
}

default
{
    state_entry()
    {
        read_config();
        if (llGetAttached())
            llRequestPermissions(llGetOwner(),
                PERMISSION_CONTROL_CAMERA | PERMISSION_TRACK_CAMERA);
    }

    attach(key id)
    {
        if (id)
            llRequestPermissions(id,
                PERMISSION_CONTROL_CAMERA | PERMISSION_TRACK_CAMERA);
        // On detach the permission is revoked and the camera is cleared for us.
    }

    run_time_permissions(integer perm)
    {
        if (perm & PERMISSION_CONTROL_CAMERA)
            llOwnerSay("[camera] camera permission held");
        else
            llOwnerSay("[camera] camera permission NOT granted");
    }

    changed(integer change)
    {
        if (change & CHANGED_INVENTORY) read_config();
        if (change & CHANGED_OWNER) llResetScript();
    }

    dataserver(key query, string data)
    {
        if (query != gQuery) return;
        if (data == EOF)
        {
            start_listening();
            gReady = (gChannel != 0 && gAllow != []);
            llOwnerSay("[camera] config read: channel " + (string)gChannel
                + ", " + (string)llGetListLength(gAllow) + " allowed, "
                + (string)llGetListLength(gHome) + " home owner(s)");
            if (gHome == [])
                llOwnerSay("[camera] no home owner listed, so every shot will be refused");
            return;
        }
        config_line(data);
        ++gLine;
        gQuery = llGetNotecardLine(CONFIG, gLine);
    }

    listen(integer channel, string name, key id, string message)
    {
        if (llListFindList(gAllow, [llToLower((string)id)]) == -1) return;
        string text = llStringTrim(message, STRING_TRIM);
        list words = llParseString2List(llToLower(text), [" "], []);
        string verb = llList2String(words, 0);

        if (verb == "ping")
        {
            if (!gReady) reply(id, "config incomplete");
            else if (!have_camera()) reply(id, "no camera permission");
            else reply(id, "ready");
        }
        else if (verb == "me") aim_at_speaker(id, words);
        else if (verb == "look") aim_absolute(id, llToLower(text));
        else if (verb == "release")
        {
            if (have_camera()) llClearCameraParams();
            reply(id, "released");
        }
        else if (verb == "where")
        {
            if (llGetPermissions() & PERMISSION_TRACK_CAMERA)
                reply(id, "camera at " + (string)llGetCameraPos()
                    + ", facing " + (string)llRot2Fwd(llGetCameraRot()));
            else
                reply(id, "no permission to read the camera");
        }
        else reply(id, "commands: me [dist] [bearing] [height] | look <x,y,z> from <x,y,z> | where | release | ping");
    }
}
