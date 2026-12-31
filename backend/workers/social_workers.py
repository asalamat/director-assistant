"""Social platform autopilot workers — LinkedIn and Instagram scheduled posting."""
import asyncio


async def _linkedin_scheduler_loop(app: "object") -> None:
    """Publish scheduled LinkedIn posts when their scheduled_at time arrives."""
    while True:
        try:
            cache = app.state.cache
            from datetime import datetime, timedelta
            now = datetime.now()
            now_str = now.strftime("%Y-%m-%dT%H:%M")
            cutoff_str = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M")
            with cache._conn() as conn:
                rows = conn.execute(
                    "SELECT * FROM linkedin_posts WHERE status='scheduled' AND scheduled_at <= ? ORDER BY scheduled_at LIMIT 10",
                    (now_str,),
                ).fetchall()
            for row in rows:
                try:
                    # Posts more than 24 hours overdue were stuck — mark missed
                    if (row["scheduled_at"] or "") < cutoff_str:
                        with cache._conn() as conn:
                            conn.execute(
                                "UPDATE linkedin_posts SET status='missed' WHERE id=?",
                                (row["id"],),
                            )
                        print(f"[linkedin-scheduler] missed (overdue) id={row['id']} was={row['scheduled_at']}")
                        continue
                    from routers.social import _publish_to_linkedin, _get_linkedin_settings
                    settings = _get_linkedin_settings()
                    result = await _publish_to_linkedin(
                        row["post_text"],
                        settings,
                        row["image_url"] or "",
                        row["content_type"] or "image+text",
                    )
                    with cache._conn() as conn:
                        if "error" in result:
                            conn.execute(
                                "UPDATE linkedin_posts SET status='failed' WHERE id=?",
                                (row["id"],),
                            )
                            print(f"[linkedin-scheduler] failed id={row['id']}: {result['error']}")
                        else:
                            conn.execute(
                                """UPDATE linkedin_posts
                                   SET status='published', published_at=datetime('now'),
                                       linkedin_post_id=?
                                   WHERE id=?""",
                                (result.get("linkedin_post_id", ""), row["id"]),
                            )
                            print(f"[linkedin-scheduler] published id={row['id']}")
                except Exception as e:
                    print(f"[linkedin-scheduler] error id={row['id']}: {e}")
        except Exception as e:
            print(f"[linkedin-scheduler] loop error: {e}")
        await asyncio.sleep(60)


def _linkedin_autopilot_failed(cache, row_id: int, error: str) -> None:
    """Show the failure in the UI and retry in 1h, not every 5 min (each try costs AI calls)."""
    from datetime import datetime, timedelta
    retry_at = (datetime.now() + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
    with cache._conn() as conn:
        conn.execute("UPDATE linkedin_autopilot SET last_error=?, next_post_at=? WHERE id=?",
                     (error[:500], retry_at, row_id))


async def _linkedin_autopilot_loop(app: "object") -> None:
    """Generate and publish LinkedIn posts on autopilot schedule."""
    import json, uuid
    while True:
        try:
            cache = app.state.cache
            from datetime import datetime, timedelta
            from routers.social import _get_linkedin_settings, _get_openai_key, _publish_to_linkedin, _ensure_tables
            _ensure_tables(cache)  # worker can run before any page visit migrates the schema

            with cache._conn() as conn:
                row = conn.execute(
                    "SELECT * FROM linkedin_autopilot WHERE enabled=1 ORDER BY id LIMIT 1"
                ).fetchone()

            if not row:
                await asyncio.sleep(300)
                continue

            now = datetime.now()
            now_str = now.strftime("%Y-%m-%dT%H:%M")
            next_post_at = row["next_post_at"] or ""

            if next_post_at and next_post_at > now_str:
                await asyncio.sleep(60)
                continue

            topics = json.loads(row["topics"] or "[]")
            if not topics:
                await asyncio.sleep(300)
                continue

            topic_index = int(row["topic_index"] or 0)
            topic = topics[topic_index % len(topics)]
            content_type = row["content_type"] or "image+text"
            template_prompt = row["template_prompt"] or ""
            require_review = int(row["require_review"] or 0) if "require_review" in row.keys() else 0
            fixed_hashtags = json.loads(row["fixed_hashtags"] or "[]") if "fixed_hashtags" in row.keys() else []

            advisor = app.state.advisor
            ant = getattr(advisor.ai, "_anthropic", None)
            post_system = (
                "You write LinkedIn posts for an experienced IT and security leader, in their own voice. "
                "Write like a real person talking to peers: first person, plain words, short sentences mixed with longer ones, "
                "one concrete example or opinion from practice, and a clear point of view. "
                "Never use em dashes or en dashes. Avoid AI-sounding words and phrases such as: delve, leverage, unlock, "
                "game-changer, landscape, realm, robust, seamless, navigate, elevate, in today's fast-paced world, "
                "it's not just X it's Y, let's dive in. No rhetorical-question openers, no lists of three for rhythm, "
                "no motivational closing lines. At most one emoji, or none. "
                "Output ONLY the post text: no JSON, no code blocks, no labels, no hashtags. "
                "Keep it under 2800 characters (LinkedIn truncates at 3000)."
            )
            # Template prompts describe the image style, so they only feed the image prompt below.
            post_prompt = (
                f"Write a LinkedIn post about: {topic}.\n"
                "Open with a specific observation or a short story, not a generic statement. "
                "Use real line breaks between short paragraphs. End with a genuine question or a practical takeaway."
            )
            try:
                ai_call = ant.messages.create if ant else advisor.ai.messages.create
                resp = await ai_call(model="claude-sonnet-4-6", max_tokens=1500,
                                     system=post_system,
                                     messages=[{"role": "user", "content": post_prompt}])
                post_text = resp.content[0].text.strip()
                # Models still slip in dashes; they are the most obvious AI tell on LinkedIn.
                post_text = post_text.replace(" — ", ", ").replace("—", ", ").replace(" – ", ", ")
            except Exception as e:
                print(f"[linkedin-autopilot] post generation failed for '{topic}': {e}")
                _linkedin_autopilot_failed(cache, row["id"], f"Post generation failed: {e}")
                await asyncio.sleep(300)
                continue

            # Append hashtags — fixed (always included) + AI-generated
            try:
                ht_prompt = f"Give 5 LinkedIn hashtags for: {topic}. Return ONLY comma-separated words without #."
                ht_resp = await ai_call(model="claude-haiku-4-5-20251001", max_tokens=80,
                                        messages=[{"role": "user", "content": ht_prompt}])
                ai_tags = [h.strip().lstrip("#") for h in ht_resp.content[0].text.split(",") if h.strip()][:5]
            except Exception:
                ai_tags = []
            all_tags = list(dict.fromkeys(fixed_hashtags + ai_tags))
            if all_tags:
                post_text += "\n\n" + " ".join(f"#{t.lstrip('#')}" for t in all_tags)

            image_url = ""
            if content_type in ("image", "image+text"):
                openai_key = _get_openai_key()
                if not openai_key:
                    print(f"[linkedin-autopilot] MISSING OpenAI key — no image generated for '{topic}'. Add an OpenAI key in Settings → AI tab.")
                elif not openai_key.startswith("sk-"):
                    print(f"[linkedin-autopilot] OpenAI key invalid (not starting with sk-) — no image for '{topic}'.")
                if openai_key and openai_key.startswith("sk-"):
                    try:
                        if template_prompt:
                            style_rules = (
                                f"Follow this visual style closely: {template_prompt}\n"
                                "Any text, headings or notes shown in the image must be about this post's topic and key points, "
                                "short and spelled correctly. Replace any example content in the style with this post's content."
                            )
                        else:
                            style_rules = (
                                "Photorealistic or clean editorial style, natural lighting, no text, no logos, no faces."
                            )
                        dp_prompt = (
                            f"Topic: {topic}\n\nPost:\n{post_text[:1500]}\n\n"
                            "Write an image generation prompt for a picture that clearly illustrates THIS post. "
                            "Pick one concrete scene or object a reader would instantly connect to the topic "
                            "(for example a laptop showing a login prompt for identity security, a server rack for operating systems, "
                            "an AI chat window on a screen for AI agents). Avoid generic abstract glowing networks, brains, or circuit backgrounds.\n"
                            f"{style_rules}\n"
                            "Return ONLY the prompt text, 2-4 sentences."
                        )
                        dp_resp = await ai_call(model="claude-haiku-4-5-20251001", max_tokens=300,
                                                messages=[{"role": "user", "content": dp_prompt}])
                        dalle_prompt = dp_resp.content[0].text.strip()
                    except Exception:
                        dalle_prompt = (
                            f"{template_prompt} {topic}." if template_prompt
                            else f"Professional LinkedIn post image for: {topic}. Clean, modern, business-appropriate."
                        )
                    # Build model list respecting user's preferred image model
                    from routers.social import IMAGE_MODELS as _ALL_IMG_MODELS
                    _preferred = _get_linkedin_settings().get("image_model", "gpt-image-2") or "gpt-image-2"
                    _model_list = [_preferred] + [m for m in _ALL_IMG_MODELS if m != _preferred]
                    try:
                        import httpx, base64 as _b64
                        async with httpx.AsyncClient(timeout=120.0) as http:
                            for _img_model in _model_list:
                                # No response_format: OpenAI rejects it ("Unknown parameter") for this key; URL responses are downloaded below
                                payload: dict = {"model": _img_model, "prompt": dalle_prompt[:4000], "n": 1, "size": "1024x1024"}
                                ir = await http.post(
                                    "https://api.openai.com/v1/images/generations",
                                    headers={"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"},
                                    json=payload,
                                )
                                if ir.status_code == 200:
                                    item = ir.json().get("data", [{}])[0]
                                    b64_data = item.get("b64_json", "")
                                    if not b64_data:
                                        raw_url = item.get("url", "")
                                        if raw_url:
                                            try:
                                                dl = await http.get(raw_url, follow_redirects=True)
                                                if dl.status_code == 200:
                                                    b64_data = _b64.b64encode(dl.content).decode()
                                                else:
                                                    print(f"[linkedin-autopilot] image URL download failed {dl.status_code}")
                                            except Exception as _de:
                                                print(f"[linkedin-autopilot] image URL download error: {_de}")
                                    if b64_data:
                                        image_url = "data:image/png;base64," + b64_data
                                        print(f"[linkedin-autopilot] image generated via {_img_model}")
                                        break
                                    else:
                                        print(f"[linkedin-autopilot] {_img_model} returned 200 but no image data — trying next")
                                else:
                                    err_body = ir.text[:200]
                                    print(f"[linkedin-autopilot] {_img_model} {ir.status_code}: {err_body}")
                    except Exception as e:
                        print(f"[linkedin-autopilot] image generation failed: {e}")

            if content_type in ("image", "image+text") and not image_url:
                print(f"[linkedin-autopilot] image generation failed for '{topic}' — publishing text-only fallback")

            post_id = str(uuid.uuid4())
            if require_review:
                with cache._conn() as conn:
                    conn.execute(
                        """INSERT INTO linkedin_posts (id, topic, post_text, image_url, content_type, status, created_at)
                           VALUES (?, ?, ?, ?, ?, 'pending_review', datetime('now'))""",
                        (post_id, topic, post_text, image_url, content_type),
                    )
                print(f"[linkedin-autopilot] '{topic}' queued for review (post {post_id})")
            else:
                settings = _get_linkedin_settings()
                result = await _publish_to_linkedin(post_text, settings, image_url, content_type)
                if "error" in result:
                    print(f"[linkedin-autopilot] publish failed for '{topic}': {result['error']}")
                    _linkedin_autopilot_failed(cache, row["id"], result["error"])
                    await asyncio.sleep(300)
                    continue

                with cache._conn() as conn:
                    conn.execute(
                        """INSERT INTO linkedin_posts (id, topic, post_text, image_url, content_type, status, published_at, linkedin_post_id)
                           VALUES (?, ?, ?, ?, ?, 'published', datetime('now'), ?)""",
                        (post_id, topic, post_text, image_url, content_type, result.get("linkedin_post_id", "")),
                    )

            new_index = (topic_index + 1) % len(topics)
            interval_days = int(row["interval_days"] or 7)
            post_time = row["post_time"] or "09:00"
            h, m = (post_time + ":00").split(":")[:2]
            next_dt = now + timedelta(days=interval_days)
            next_post_at_new = next_dt.strftime(f"%Y-%m-%dT{h.zfill(2)}:{m.zfill(2)}")

            with cache._conn() as conn:
                conn.execute(
                    "UPDATE linkedin_autopilot SET topic_index=?, last_post_at=?, next_post_at=?, last_error=NULL WHERE id=?",
                    (new_index, now_str, next_post_at_new, row["id"]),
                )
            print(f"[linkedin-autopilot] posted '{topic}' → next: {next_post_at_new} (topic {new_index + 1}/{len(topics)})")

        except Exception as e:
            print(f"[linkedin-autopilot] loop error: {e}")
        await asyncio.sleep(300)


async def _instagram_autopilot_loop(app: "object") -> None:
    """Generate and publish Instagram posts on autopilot schedule."""
    import json, uuid
    while True:
        try:
            cache = app.state.cache
            from datetime import datetime, timedelta
            from routers.instagram import (
                _get_instagram_settings, _get_openai_key,
                _publish_to_instagram, _upload_to_ftp, _ensure_tables,
            )

            _ensure_tables(cache)
            with cache._conn() as conn:
                row = conn.execute(
                    "SELECT * FROM instagram_autopilot WHERE enabled=1 ORDER BY id LIMIT 1"
                ).fetchone()

            if not row:
                await asyncio.sleep(300)
                continue

            now = datetime.now()
            now_str = now.strftime("%Y-%m-%dT%H:%M")
            next_post_at = row["next_post_at"] or ""

            if next_post_at and next_post_at > now_str:
                await asyncio.sleep(60)
                continue

            topics = json.loads(row["topics"] or "[]")
            if not topics:
                await asyncio.sleep(300)
                continue

            topic_index = int(row["topic_index"] or 0)
            topic = topics[topic_index % len(topics)]
            tone = row["tone"] or "Inspiring"
            hashtag_count = int(row["hashtag_count"] or 15)
            content_type = row["content_type"] or "image+text"

            advisor = app.state.advisor
            ant = getattr(advisor.ai, "_anthropic", None)
            ai_call = ant.messages.create if ant else advisor.ai.messages.create

            caption_system = (
                "You are an Instagram caption writer. Output ONLY the caption text — "
                "no JSON, no code blocks, no labels, no hashtags in the body."
            )
            caption_prompt = (
                f"Write an engaging Instagram caption about: {topic}.\n"
                f"Tone: {tone}. Use line breaks and emojis where natural. "
                "Do NOT include hashtags. Output ONLY the caption text."
            )
            try:
                resp = await ai_call(model="claude-haiku-4-5-20251001", max_tokens=600,
                                     system=caption_system,
                                     messages=[{"role": "user", "content": caption_prompt}])
                caption = resp.content[0].text.strip()
            except Exception as e:
                print(f"[ig-autopilot] caption generation failed for '{topic}': {e}")
                await asyncio.sleep(300)
                continue

            hashtags: list = []
            try:
                ht_prompt = (
                    f"Give {hashtag_count} Instagram hashtags for a post about: {topic}. "
                    "Return ONLY comma-separated words without the # symbol."
                )
                ht_resp = await ai_call(model="claude-haiku-4-5-20251001", max_tokens=120,
                                        messages=[{"role": "user", "content": ht_prompt}])
                hashtags = [h.strip().lstrip("#") for h in ht_resp.content[0].text.split(",")
                            if h.strip() and len(h.strip()) < 35][:hashtag_count]
            except Exception:
                pass

            image_url = ""
            if content_type in ("image", "image+text"):
                openai_key = _get_openai_key()
                if openai_key and openai_key.startswith("sk-"):
                    ig_settings = _get_instagram_settings()
                    has_ftp = bool(ig_settings.get("ftp_host"))
                    img_prompt = (
                        f"Vibrant square Instagram image for a post about: {topic}. "
                        f"Tone: {tone}. Instagram-appropriate, no text overlays."
                    )
                    import httpx
                    async with httpx.AsyncClient(timeout=120.0) as http:
                        for mdl in ("gpt-image-2", "gpt-image-1-mini", "dall-e-3"):
                            ir = await http.post(
                                "https://api.openai.com/v1/images/generations",
                                headers={"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"},
                                json={"model": mdl, "prompt": img_prompt[:4000], "n": 1, "size": "1024x1024"},
                            )
                            if ir.status_code == 200:
                                item = ir.json().get("data", [{}])[0]
                                raw_url = item.get("url", "")
                                if not raw_url and item.get("b64_json"):
                                    if has_ftp:
                                        raw_url = f"data:image/png;base64,{item['b64_json']}"
                                    else:
                                        # Can't serve base64 to Instagram without FTP — try next model
                                        print(f"[ig-autopilot] {mdl} returned b64 but no FTP configured — trying next model")
                                        continue
                                if raw_url:
                                    if raw_url.startswith("data:") and has_ftp:
                                        try:
                                            raw_url = await _upload_to_ftp(raw_url, ig_settings)
                                        except Exception as _fe:
                                            print(f"[ig-autopilot] FTP upload failed for {mdl}: {_fe}")
                                            raw_url = ""
                                    if raw_url and not raw_url.startswith("data:"):
                                        image_url = raw_url
                                        break
                                    else:
                                        print(f"[ig-autopilot] {mdl} produced unusable image URL — trying next")
                            else:
                                print(f"[ig-autopilot] {mdl} {ir.status_code}: {ir.text[:200]}")

            hashtag_line = " ".join(f"#{h}" for h in hashtags)
            full_caption = caption + ("\n\n" + hashtag_line if hashtag_line else "")

            # Instagram requires a public URL — skip post and advance schedule if no usable image
            if content_type in ("image", "image+text") and not image_url:
                print(f"[ig-autopilot] no usable image URL for '{topic}' — skipping post, advancing schedule")
                new_index = (topic_index + 1) % len(topics)
                interval_days = int(row["interval_days"] or 3)
                post_time = row["post_time"] or "09:00"
                _h, _m = (post_time + ":00").split(":")[:2]
                next_dt = now + timedelta(days=interval_days)
                next_post_at_new = next_dt.strftime(f"%Y-%m-%dT{_h.zfill(2)}:{_m.zfill(2)}")
                with cache._conn() as conn:
                    conn.execute(
                        "UPDATE instagram_autopilot SET topic_index=?, next_post_at=? WHERE id=?",
                        (new_index, next_post_at_new, row["id"]),
                    )
                await asyncio.sleep(300)
                continue

            settings = _get_instagram_settings()
            result = await _publish_to_instagram(settings, image_url, full_caption)
            if "error" in result:
                print(f"[ig-autopilot] publish failed for '{topic}': {result['error']}")
                await asyncio.sleep(300)
                continue

            post_id = str(uuid.uuid4())
            with cache._conn() as conn:
                conn.execute(
                    """INSERT INTO instagram_history
                       (id, caption, hashtags, image_url, content_type, status, published_at, ig_media_id)
                       VALUES (?, ?, ?, ?, ?, 'published', datetime('now'), ?)""",
                    (post_id, caption, json.dumps(hashtags), image_url, content_type,
                     result.get("ig_media_id", "")),
                )

            new_index = (topic_index + 1) % len(topics)
            interval_days = int(row["interval_days"] or 3)
            post_time = row["post_time"] or "09:00"
            h, m = (post_time + ":00").split(":")[:2]
            next_dt = now + timedelta(days=interval_days)
            next_post_at_new = next_dt.strftime(f"%Y-%m-%dT{h.zfill(2)}:{m.zfill(2)}")
            with cache._conn() as conn:
                conn.execute(
                    "UPDATE instagram_autopilot SET topic_index=?, last_post_at=?, next_post_at=? WHERE id=?",
                    (new_index, now_str, next_post_at_new, row["id"]),
                )
            print(f"[ig-autopilot] posted '{topic}' → next: {next_post_at_new} (topic {new_index + 1}/{len(topics)})")

        except Exception as e:
            print(f"[ig-autopilot] loop error: {e}")
        await asyncio.sleep(300)
